"""Regression tests for native enum qualification and source-local repair."""
from __future__ import annotations

import copy
import json
import struct
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src"
FIXTURES = ROOT / "fixtures"
sys.path.insert(0, str(SOURCE))

from native_manifest import (USE_SITE_FORMAT, USE_SITE_SCHEMA_VERSION, _validate_pe_pair,
                             canonical_hash, validate_native_manifest)
from pe_identity import pe_identity
from qualification import (_class_scope_intervals, _match_native, _native_maps,
                           _tree_fingerprint, qualify_sdk)
from repair import apply_plan, build_patched_files, current_file_hashes
from source import parse_source, scan_sdk
from codeview import MsfPdb
from enum_reconstruction import _change_report, main
from use_site_evidence import (_read_field_records, build_use_site_evidence,
                               generated_field_owner_members)


class EnumReconstructionTests(unittest.TestCase):
    """Exercise evidence checks, membership classification, and idempotent edits."""

    def setUp(self) -> None:
        build_root = ROOT / "build"
        build_root.mkdir(parents=True, exist_ok=True)
        self._temporary = tempfile.TemporaryDirectory(dir=build_root, prefix="test-run-")
        self.root = Path(self._temporary.name) / "SDK"
        self.root.mkdir()
        (self.root / "GeneratedEnumFixture.hpp").write_bytes(
            (FIXTURES / "GeneratedEnumFixture.hpp").read_bytes()
        )
        self.manifest = json.loads((FIXTURES / "NativeFixtureEvidence.json").read_text(encoding="utf-8"))
        self.plan = qualify_sdk(self.root, "Client", "TestFixture", self.manifest)

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def test_owner_scope_reconciles_final_inheritance_and_ignores_elaborated_types(self) -> None:
        code = (
            "class Forward;\n"
            "class Forward* PointerMember;\n"
            "void Use(TSubclassOf<class Forward> Value) { int local; }\n"
            "struct alignas(16) StorageOwner final : BaseType\n"
            "{\n"
            "    EStorageType Value;\n"
            "};\n"
        )
        scopes = _class_scope_intervals(code)
        self.assertEqual([scope["name"] for scope in scopes], ["StorageOwner"])
        value_offset = code.index("EStorageType Value")
        self.assertEqual(
            [scope["name"] for scope in scopes if scope["open"] < value_offset < scope["close"]],
            ["StorageOwner"],
        )

    def test_artificial_members_are_not_limited_to_sentinel_names_or_ranges(self) -> None:
        members = self._members_by_identity()
        self.assertEqual(members["Fixture.Plain"]["Plain_MAX"]["classification"], "generated-only")
        self.assertEqual(members["Fixture.Flags"]["MAX"]["classification"], "generated-only")
        self.assertEqual(members["Fixture.ExplicitCount"]["GeneratedOnly"]["classification"], "generated-only")
        self.assertEqual(members["Fixture.SignedValues"]["Signed_MIN"]["classification"], "generated-only")
        self.assertEqual(members["Fixture.SignedValues"]["SignedUnderflow"]["classification"], "generated-only")
        self.assertEqual(members["Fixture.ExplicitMax"]["ExplicitMax_MAX"]["classification"], "genuine-correct")
        self.assertEqual(members["Fixture.ExplicitMin"]["ExplicitMin_MIN"]["classification"], "genuine-correct")
        self.assertEqual(members["Fixture.ExplicitCount"]["ExplicitCount_COUNT"]["classification"], "genuine-correct")
        self.assertEqual(members["Fixture.ExplicitInvalid"]["ExplicitInvalid_INVALID"]["classification"], "genuine-correct")
        self.assertEqual(members["Fixture.OddSentinel"]["OddSentinelTerminal"]["generatedValue"], "18446744073709551615")

    def test_multiple_identifier_prefix_groups_are_independent_and_stable(self) -> None:
        row = next(item for item in self.plan["declarations"] if item["identity"] == "Fixture.GroupedPrefixes")
        members = {member["generatedName"]: member for member in row["members"]}
        self.assertEqual(len(members), 6)
        self.assertTrue(all(member["classification"] == "genuine-identifier-mismatch" for member in members.values()))
        corrections = [action for action in self.plan["actions"]
                       if action["declarationId"] == row["declarationId"] and action["kind"] == "correct-member"]
        self.assertEqual(len(corrections), 6)
        apply_plan(self.root, self.plan, apply=True)
        second_plan = qualify_sdk(self.root, "Client", "TestFixture", self.manifest)
        self.assertFalse(any(action["declarationId"] == row["declarationId"]
                             for action in second_plan["actions"]))

    def test_same_enum_name_and_shared_values_without_member_names_do_not_match(self) -> None:
        altered = copy.deepcopy(self.manifest)
        record = next(item for item in altered["nativeEnums"] if item["name"] == "Fixture::Plain")
        record["members"] = [{**member, "name": "Unrelated" + str(index)}
                             for index, member in enumerate(record["members"])]
        _, _, declarations = parse_source(self.root / "GeneratedEnumFixture.hpp", self.root)
        declaration = next(item for item in declarations if item.identity == "Fixture.Plain")
        matched, candidates, diagnostics = _match_native(declaration, _native_maps(altered))
        self.assertIsNone(matched)
        self.assertTrue(any(item["record"]["name"] == "Fixture::Plain" and item["exactPairs"] == 0
                            and item["prefix"] is None for item in diagnostics))

    def test_candidate_report_separates_name_agreement_from_exact_name_value_pair(self) -> None:
        altered = copy.deepcopy(self.manifest)
        record = next(item for item in altered["nativeEnums"] if item["name"] == "Fixture::Plain")
        _, _, declarations = parse_source(self.root / "GeneratedEnumFixture.hpp", self.root)
        declaration = next(item for item in declarations if item.identity == "Fixture.Plain")
        generated_name = declaration.members[0].name
        record["members"] = [{**member, "name": "Unrelated" + str(index),
                              "value": str(int(member["value"]) + 1000)}
                             for index, member in enumerate(record["members"])]
        record["members"][0]["name"] = generated_name
        matched, _, diagnostics = _match_native(declaration, _native_maps(altered))
        candidate = next(item for item in diagnostics if item["record"]["name"] == "Fixture::Plain")
        self.assertIsNone(matched)
        self.assertEqual(candidate["diagnosticStatus"], "rejected-name-only-agreement")
        self.assertEqual(candidate["memberNameAgreements"], [generated_name])
        self.assertEqual(candidate["exactNameValuePairs"], [])

    def test_basic_hpp_is_excluded_from_reconstruction_inventory(self) -> None:
        basic_dir = self.root / "SDK"
        basic_dir.mkdir()
        basic = basic_dir / "Basic.hpp"
        basic.write_text("enum EObjectFlags { BeginDestroyed = 1, } ;\n", encoding="utf-8")
        before = basic.read_bytes()
        scanned = scan_sdk(self.root)
        self.assertNotIn("Basic.hpp", [path.name for path, _, _, _ in scanned])
        plan = qualify_sdk(self.root, "Client", "TestFixture", self.manifest)
        self.assertFalse(any(path.endswith("Basic.hpp") for path in plan["sourceFileHashes"]))
        self.assertFalse(any(path.endswith("Basic.hpp") for path in current_file_hashes(self.root)))
        apply_plan(self.root, plan, apply=True)
        self.assertEqual(basic.read_bytes(), before)

    def test_requalifying_corrected_sdk_has_no_active_actions(self) -> None:
        apply_plan(self.root, self.plan, apply=True)
        second = qualify_sdk(self.root, "Client", "TestFixture", self.manifest)
        self.assertFalse([action for action in second["actions"] if not action.get("deferred")])
        self.assertEqual(second["sourceTreeSha256"], second["sourceTreeSha256After"])

    def test_interrupted_partial_apply_requires_a_fresh_clean_copy(self) -> None:
        (self.root / "SecondGeneratedEnumFixture.hpp").write_bytes(
            (FIXTURES / "GeneratedEnumFixture.hpp").read_bytes())
        plan = qualify_sdk(self.root, "Client", "TestFixture", self.manifest)
        patched = build_patched_files(self.root, plan)
        self.assertGreaterEqual(len(patched), 2)
        first_path = next(iter(patched))
        untouched = {relative: (self.root / relative).read_bytes()
                     for relative in patched if relative != first_path}
        (self.root / first_path).write_bytes(patched[first_path])
        with self.assertRaisesRegex(ValueError, "does not match the evidence-bound source snapshot"):
            apply_plan(self.root, plan, apply=True)
        for relative, content in untouched.items():
            self.assertEqual((self.root / relative).read_bytes(), content)

    def test_build_stamp_mismatch_is_rejected_before_apply(self) -> None:
        (self.root / "build_cl.txt").write_text("456\n", encoding="utf-8")
        before = (self.root / "GeneratedEnumFixture.hpp").read_bytes()
        status = main(["repair", "--target", "Client", "--build-id", "++Earth20+Kobalt-CL-123",
                       "--sdk-root", str(self.root), "--evidence", str(self.root / "missing.json"), "--apply"])
        self.assertEqual(status, 2)
        self.assertEqual((self.root / "GeneratedEnumFixture.hpp").read_bytes(), before)

    def test_signed_char_primitive_codeview_type_is_int8(self) -> None:
        self.assertEqual(MsfPdb.primitive(0x10), ("int8", 1, True))

    def test_combined_client_server_change_report_is_complete(self) -> None:
        client = {"target": "Client", "gameBuildId": "CL-131596", "declarations": [
            {"declarationId": "x", "identity": "Game.EFoo", "sourceFile": "Foo.hpp"}], "actions": [
            {"kind": "remove-member", "declarationId": "x", "generatedName": "Foo_MAX", "generatedValue": "4"},
            {"kind": "correct-member", "declarationId": "x", "generatedName": "Old", "nativeName": "New",
             "generatedValue": "2", "nativeValue": "2"}]}
        server = copy.deepcopy(client)
        server["target"] = "Server"
        report = _change_report([client, server])
        self.assertEqual(report["counts"]["Client"], {"removed": 1, "renamed": 1})
        self.assertEqual(report["targets"]["Server"]["removed"][0]["generatedName"], "Foo_MAX")
        self.assertEqual(report["targets"]["Client"]["renamed"][0]["sourceFile"], "Foo.hpp")

    def test_identifier_can_be_corrected_while_unrepresentable_value_is_deferred(self) -> None:
        row = next(item for item in self.plan["declarations"] if item["identity"] == "Fixture.PrefixAndNumeric")
        member = next(item for item in row["members"] if item["generatedName"] == "D")
        self.assertEqual(member["classification"], "genuine-identifier-mismatch")
        action = next(item for item in self.plan["actions"]
                      if item.get("declarationId") == row["declarationId"] and item.get("generatedName") == "D")
        self.assertTrue(action["correctName"])
        self.assertEqual(action["nativeValue"], "-129")
        apply_plan(self.root, self.plan, apply=True)
        text = (self.root / "GeneratedEnumFixture.hpp").read_text(encoding="utf-8")
        section = text.split("enum class EPrefixAndNumeric", 1)[1].split("};", 1)[0]
        self.assertIn(": int16", section)
        self.assertIn("Numeric_D = -129", section)
        after = qualify_sdk(self.root, "Client", "TestFixture", self.manifest)
        self.assertFalse(any(action.get("declarationId") == row["declarationId"] and action["kind"] == "remove-member"
                             for action in after["actions"]))

    def test_numeric_identifier_missing_and_datatype_actions_are_separate(self) -> None:
        kinds = [action["kind"] for action in self.plan["actions"]]
        self.assertIn("correct-member", kinds)
        self.assertIn("restore-member", kinds)
        self.assertIn("correct-underlying", kinds)
        self.assertTrue(any(action.get("nativeName") == "PlainNext" for action in self.plan["actions"]))
        sparse_group = next(group for group in self.plan["datatypeGroups"]
                            if group["identity"] == "Fixture.Sparse")
        self.assertEqual(sparse_group["status"], "applied")
        self.assertTrue(any(action.get("nativeName") == "SparseC" for action in self.plan["actions"]))

    def test_ambiguous_duplicate_and_incomplete_evidence_stays_unresolved(self) -> None:
        declarations = {row["identity"]: row for row in self.plan["declarations"]}
        self.assertEqual(declarations["Fixture.Left.Shared"]["matchStatus"], "ambiguous")
        self.assertEqual(declarations["Fixture.Incomplete"]["matchStatus"], "unmatched")
        duplicate = self._members_by_identity()["Fixture.DuplicateValue"]
        self.assertEqual(duplicate["DuplicateGenerated"]["classification"], "unresolved")

    def test_unmatched_identifier_with_unique_native_value_is_not_restored_twice(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        manifest["nativeEnums"] = [{
            "kind": "enum", "recordTypeIndex": "0x7777", "name": "SingleName",
            "uniqueName": "", "complete": True, "memberCountDeclared": 1,
            "memberCountExtracted": 1, "underlying": {"type": "uint8", "size": 1, "signed": False},
            "members": [{"name": "NativeSpelling", "value": "7"}],
        }]
        manifest["provenance"]["enumRecordCount"] = 1
        manifest["provenance"]["completeRecordCount"] = 1
        manifest.pop("contentSha256")
        manifest["contentSha256"] = canonical_hash(manifest)
        (self.root / "SingleName.hpp").write_text(
            "enum class SingleName : std::uint8_t { GeneratedSpelling = 7, };\n", encoding="utf-8")
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest)
        row = next(item for item in plan["declarations"] if item["name"] == "SingleName")
        self.assertEqual(row["members"][0]["classification"], "unresolved")
        self.assertFalse(any(action.get("declarationId") == row["declarationId"] and action["kind"] == "restore-member"
                             for action in plan["actions"]))

    def test_exact_complete_empty_native_enum_qualifies_generated_only_max(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        record = copy.deepcopy(next(item for item in manifest["nativeEnums"]
                                    if item["name"] == "Fixture::Plain"))
        record.update({"name": "EmptyNative", "uniqueName": ".?AW4EmptyNative@@",
                       "recordTypeIndices": ["0x7777"], "members": [],
                       "memberCountDeclared": 0, "memberCountExtracted": 0})
        manifest["nativeEnums"] = [record]
        manifest["provenance"]["enumRecordCount"] = 1
        manifest["provenance"]["completeRecordCount"] = 1
        manifest.pop("contentSha256")
        manifest["contentSha256"] = canonical_hash(manifest)
        (self.root / "EmptyNative.hpp").write_text(
            "enum class EmptyNative : std::uint8_t { EmptyNative_MAX = 1, };\n", encoding="utf-8")

        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest)
        row = next(item for item in plan["declarations"] if item["name"] == "EmptyNative")
        self.assertEqual(row["matchStatus"], "matched-complete-unique")
        self.assertEqual(row["members"][0]["classification"], "generated-only")
        self.assertTrue(any(action.get("declarationId") == row["declarationId"]
                            and action["kind"] == "remove-member"
                            and action["generatedName"] == "EmptyNative_MAX" for action in plan["actions"]))
        apply_plan(self.root, plan, apply=True)
        self.assertIn("enum class EmptyNative : std::uint8_t { };",
                      (self.root / "EmptyNative.hpp").read_text(encoding="utf-8"))
        second = qualify_sdk(self.root, "Client", "TestFixture", manifest)
        self.assertFalse(any(action.get("declarationId") == row["declarationId"]
                             for action in second["actions"]))

    def test_empty_native_enum_requires_unique_complete_exact_storage_record(self) -> None:
        base = copy.deepcopy(self.manifest)
        record = copy.deepcopy(next(item for item in base["nativeEnums"]
                                    if item["name"] == "Fixture::Plain"))
        record.update({"name": "EmptyNative", "uniqueName": ".?AW4EmptyNative@@",
                       "recordTypeIndices": ["0x7777"], "members": [],
                       "memberCountDeclared": 0, "memberCountExtracted": 0})
        (self.root / "EmptyNative.hpp").write_text(
            "enum class EmptyNative : std::uint8_t { EmptyNative_MAX = 1, };\n", encoding="utf-8")

        cases = []
        incomplete = copy.deepcopy(record)
        incomplete["complete"] = False
        incomplete["forwardReference"] = True
        cases.append([incomplete])
        conflicting = copy.deepcopy(record)
        conflicting["underlying"] = {"type": "uint16", "size": 2, "signed": False, "typeIndex": "0x21"}
        conflicting["recordTypeIndices"] = ["0x7778"]
        cases.append([record, conflicting])
        wrong_storage = copy.deepcopy(record)
        wrong_storage["underlying"] = {"type": "uint16", "size": 2, "signed": False, "typeIndex": "0x21"}
        cases.append([wrong_storage])
        for records in cases:
            manifest = copy.deepcopy(base)
            manifest["nativeEnums"] = records
            manifest["provenance"]["enumRecordCount"] = len(records)
            manifest["provenance"]["completeRecordCount"] = sum(item["complete"] for item in records)
            manifest.pop("contentSha256")
            manifest["contentSha256"] = canonical_hash(manifest)
            plan = qualify_sdk(self.root, "Client", "TestFixture", manifest)
            row = next(item for item in plan["declarations"] if item["name"] == "EmptyNative")
            self.assertEqual(row["matchStatus"], "unmatched")
            self.assertEqual(row["members"][0]["classification"], "unresolved")
            self.assertFalse(any(action.get("declarationId") == row["declarationId"]
                                 and action["kind"] == "remove-member" for action in plan["actions"]))

    def test_empty_native_enum_checks_incomplete_same_name_records(self) -> None:
        base = copy.deepcopy(self.manifest)
        complete = copy.deepcopy(next(item for item in base["nativeEnums"]
                                      if item["name"] == "Fixture::Plain"))
        complete.update({"name": "EmptyNative", "uniqueName": ".?AW4EmptyNative@@",
                         "recordTypeIndices": ["0x7777"], "members": [],
                         "memberCountDeclared": 0, "memberCountExtracted": 0})
        (self.root / "EmptyNative.hpp").write_text(
            "enum class EmptyNative : std::uint8_t { EmptyNative_MAX = 1, };\n", encoding="utf-8")

        def make_plan(incomplete: dict[str, object]) -> dict[str, object]:
            manifest = copy.deepcopy(base)
            manifest["nativeEnums"] = [copy.deepcopy(complete), incomplete]
            manifest["provenance"]["enumRecordCount"] = 2
            manifest["provenance"]["completeRecordCount"] = 1
            manifest.pop("contentSha256")
            manifest["contentSha256"] = canonical_hash(manifest)
            return qualify_sdk(self.root, "Client", "TestFixture", manifest)

        compatible_forward = copy.deepcopy(complete)
        compatible_forward.update({"complete": False, "forwardReference": True,
                                   "recordTypeIndices": ["0x7778"]})
        forward_plan = make_plan(compatible_forward)
        forward_row = next(item for item in forward_plan["declarations"] if item["name"] == "EmptyNative")
        self.assertEqual(forward_row["matchStatus"], "matched-complete-unique")
        self.assertEqual(forward_row["members"][0]["classification"], "generated-only")

        conflicting_definition = copy.deepcopy(complete)
        conflicting_definition.update({"complete": False, "forwardReference": False,
                                      "recordTypeIndices": ["0x7779"],
                                      "members": [{"name": "ConflictingMember", "value": "2"}],
                                      "memberCountDeclared": 1, "memberCountExtracted": 1})
        conflict_plan = make_plan(conflicting_definition)
        conflict_row = next(item for item in conflict_plan["declarations"] if item["name"] == "EmptyNative")
        self.assertEqual(conflict_row["matchStatus"], "unmatched")
        self.assertEqual(conflict_row["members"][0]["classification"], "unresolved")
        self.assertFalse(any(action.get("declarationId") == conflict_row["declarationId"]
                             and action["kind"] == "remove-member" for action in conflict_plan["actions"]))

    def test_conflicting_complete_records_do_not_select_a_winner(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        record = copy.deepcopy(next(item for item in manifest["nativeEnums"] if item["name"] == "Fixture::Plain"))
        record["recordTypeIndex"] = "0xdead"
        record["members"][1]["value"] = "9"
        manifest["nativeEnums"].append(record)
        manifest["provenance"]["enumRecordCount"] += 1
        manifest["provenance"]["completeRecordCount"] += 1
        manifest.pop("contentSha256")
        manifest["contentSha256"] = canonical_hash(manifest)
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest)
        plain = next(row for row in plan["declarations"] if row["identity"] == "Fixture.Plain")
        self.assertEqual(plain["matchStatus"], "ambiguous")
        self.assertTrue(all(member["classification"] == "unresolved" for member in plain["members"]))

    def test_report_apply_verify_and_second_apply_are_idempotent(self) -> None:
        original = (self.root / "GeneratedEnumFixture.hpp").read_bytes()
        report = apply_plan(self.root, self.plan, apply=False)
        self.assertEqual(report["status"], "report-only")
        self.assertEqual((self.root / "GeneratedEnumFixture.hpp").read_bytes(), original)
        applied = apply_plan(self.root, self.plan, apply=True)
        self.assertEqual(applied["status"], "applied")
        second = apply_plan(self.root, self.plan, apply=True)
        self.assertEqual(second["status"], "already-applied")
        text = (self.root / "GeneratedEnumFixture.hpp").read_text(encoding="utf-8")
        self.assertIn("PlainZero = 0,\n\tPlainNext = 1,\n\tPlainThird = 2,", text)
        self.assertNotIn("Plain_MAX", text)
        self.assertIn("ImplicitFourth = 3,\n\tImplicitFifth = 4,", text)
        self.assertNotIn("ImplicitGenerated", text)
        self.assertIn("SignedMinus = -7", text)
        self.assertIn("UnsignedAll = 255", text)
        self.assertNotIn("\n\tMAX = 256", text)
        self.assertIn("EPrefixStyle::Prefix_A", text)
        self.assertIn('"EPrefixStyle::A"', text)
        sparse = text.split("enum class ESparse", 1)[1].split("};", 1)[0]
        self.assertIn(": uint32", sparse)
        self.assertIn("SparseC = 4096", sparse)
        self.assertIn("// NumValues: 0x0003\n", text)

    def test_datatype_group_defers_when_a_property_or_callable_type_use_remains(self) -> None:
        source = self.root / "UsedWidened.hpp"
        source.write_text(
            "#include <cstdint>\n"
            "// Enum Fixture.UsedWidened\n"
            "enum class EUsedWidened : std::uint8_t { UsedZero = 0, UsedOne = 1, };\n"
            "inline EUsedWidened ReadUsedWidened() { return EUsedWidened::UsedOne; }\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::UsedWidened", "int32", True, 4,
                                            [("UsedZero", 0), ("UsedOne", 1)])
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.UsedWidened")
        self.assertEqual(group["status"], "deferred")
        self.assertTrue(group["sourceUses"])
        self.assertFalse(any(action.get("datatypeGroupId") == group["groupId"]
                             and action["kind"] == "correct-underlying" and not action.get("deferred")
                             for action in plan["actions"]))

    def test_exact_pdb_direct_field_evidence_allows_only_same_size_storage_group(self) -> None:
        source = self.root / "QualifiedField.hpp"
        source.write_text(
            "// Enum Fixture.QualifiedField\n"
            "enum class EQualifiedField : uint32 { QualifiedFieldZero = 0, QualifiedFieldOne = 1, };\n"
            "struct FQualifiedFieldOwner {\n"
            "\tEQualifiedField Value;\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::QualifiedField", "int32", True, 4,
                                            [("QualifiedFieldZero", 0), ("QualifiedFieldOne", 1)])
        evidence = self._direct_field_evidence(manifest, "Fixture.QualifiedField", "QualifiedField.hpp", 4, 4)
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.QualifiedField")
        self.assertEqual(group["status"], "applied")
        self.assertEqual(group["useDisposition"], "pdb-qualified-direct-fields")
        self.assertEqual(group["qualifiedFieldUseCount"], 1)

    def test_pdb_field_evidence_with_wrapper_or_size_mismatch_defers_group(self) -> None:
        source = self.root / "UnqualifiedField.hpp"
        source.write_text(
            "// Enum Fixture.UnqualifiedField\n"
            "enum class EUnqualifiedField : uint8 { UnqualifiedFieldZero = 0, UnqualifiedFieldOne = 1, };\n"
            "struct FUnqualifiedFieldOwner {\n"
            "\tEUnqualifiedField Value;\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::UnqualifiedField", "int32", True, 4,
                                            [("UnqualifiedFieldZero", 0), ("UnqualifiedFieldOne", 1)])
        evidence = self._direct_field_evidence(manifest, "Fixture.UnqualifiedField", "UnqualifiedField.hpp", 4, 1)
        evidence["fieldUses"][0]["pdbMatchedTypeForms"] = "TEnumAsByte<EUnqualifiedField>"
        evidence.pop("contentSha256")
        evidence["contentSha256"] = canonical_hash(evidence)
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.UnqualifiedField")
        self.assertEqual(group["status"], "deferred")

    def test_exact_tenumasbyte_anchor_restores_wide_enum_and_byte_field_atomically(self) -> None:
        source = self.root / "ByteBacked.hpp"
        source.write_text(
            "// Enum Fixture.ByteBacked\n"
            "enum class EByteBacked : uint8 { ByteBackedNone = 0, ByteBackedInvalid = 255, ByteBackedOther = 1, };\n"
            "struct FByteBackedOwner {\n"
            "\tEByteBacked Value; // 0x0(0x1)(ZeroConstructor)\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::ByteBacked", "int32", True, 4,
                                            [("ByteBackedNone", 0), ("ByteBackedInvalid", -1), ("ByteBackedOther", 1)])
        evidence = self._direct_field_evidence(manifest, "Fixture.ByteBacked", "ByteBacked.hpp", 4, 1)
        evidence["fieldUses"][0]["pdbMatchedTypeForms"] = "TEnumAsByte<enum EByteBacked>"
        evidence["fieldUses"][0]["sourceTypeOrExpression"] = "EByteBacked Value;"
        evidence["contentSha256"] = canonical_hash({k: v for k, v in evidence.items() if k != "contentSha256"})
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.ByteBacked")
        self.assertEqual(group["status"], "applied")
        self.assertEqual(group["qualifiedByteBackedFieldUseCount"], 1)
        self.assertEqual(len(plan["fieldStorageEdits"]), 1)
        report = apply_plan(self.root, plan, apply=False)
        self.assertEqual(report["status"], "report-only")
        apply_plan(self.root, plan, apply=True)
        text = source.read_text(encoding="utf-8")
        self.assertIn("enum class EByteBacked : int32", text)
        self.assertIn("T1ByteEnum<EByteBacked> Value; // 0x0(0x1)(ZeroConstructor)", text)
        self.assertEqual(apply_plan(self.root, plan, apply=True)["changedFiles"], 0)

    def test_signed_native_enum_byte_contract_and_mismatched_form_handling(self) -> None:
        source = self.root / "SignedByteBacked.hpp"
        source.write_text(
            "// Enum Fixture.SignedByteBacked\n"
            "enum class ESignedByteBacked : uint8 { SignedByteBackedNegative = 255, SignedByteBackedZero = 0, SignedByteBackedOther = 1, };\n"
            "struct FSignedByteBackedOwner {\n\tESignedByteBacked Value;\n};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::SignedByteBacked", "int32", True, 4,
                                            [("SignedByteBackedNegative", -1), ("SignedByteBackedZero", 0), ("SignedByteBackedOther", 1)])
        evidence = self._direct_field_evidence(manifest, "Fixture.SignedByteBacked", "SignedByteBacked.hpp", 4, 1)
        evidence["fieldUses"][0]["pdbMatchedTypeForms"] = "TEnumAsByte<enum ESignedByteBacked>"
        evidence["fieldUses"][0]["sourceTypeOrExpression"] = "ESignedByteBacked Value;"
        evidence["contentSha256"] = canonical_hash({k: v for k, v in evidence.items() if k != "contentSha256"})
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.SignedByteBacked")
        self.assertEqual(group["status"], "applied")

        evidence["fieldUses"][0]["pdbMatchedTypeForms"] = "TEnumAsByte<enum EOtherEnum>"
        evidence["contentSha256"] = canonical_hash({k: v for k, v in evidence.items() if k != "contentSha256"})
        rejected = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        rejected_group = next(item for item in rejected["datatypeGroups"] if item["identity"] == "Fixture.SignedByteBacked")
        self.assertEqual(rejected_group["status"], "deferred")

        evidence["fieldUses"][0]["pdbMatchedTypeForms"] = "TEnumAsByte<enum ESignedByteBacked>"
        evidence["fieldUses"][0]["useSiteKind"] = "parameter_storage_field"
        evidence["contentSha256"] = canonical_hash({k: v for k, v in evidence.items() if k != "contentSha256"})
        parameter_plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        parameter_group = next(item for item in parameter_plan["datatypeGroups"]
                               if item["identity"] == "Fixture.SignedByteBacked")
        self.assertEqual(parameter_group["status"], "deferred")

    def test_group_coordinates_direct_and_byte_backed_fields(self) -> None:
        source = self.root / "MixedStorage.hpp"
        source.write_text(
            "// Enum Fixture.MixedStorage\n"
            "enum class EMixedStorage : uint8 { MixedStorageZero = 0, MixedStorageOne = 1, MixedStorageOther = 2, };\n"
            "struct FMixedStorageOwner {\n"
            "\tEMixedStorage Direct; // 0x0(0x4)\n"
            "\tEMixedStorage Byte; // 0x4(0x1)\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::MixedStorage", "int32", True, 4,
                                            [("MixedStorageZero", 0), ("MixedStorageOne", 1), ("MixedStorageOther", 2)])
        evidence = self._direct_field_evidence(manifest, "Fixture.MixedStorage", "MixedStorage.hpp", 4, 4)
        direct = evidence["fieldUses"][0]
        direct.update({"containingType": "FMixedStorageOwner", "memberName": "Direct", "storageOffsetHex": "0x0",
                       "sourceTypeOrExpression": "EMixedStorage Direct;"})
        byte = dict(direct)
        byte.update({"line": "5", "memberName": "Byte", "storageOffsetHex": "0x4",
                     "sourceTypeOrExpression": "EMixedStorage Byte;", "pdbMatchedTypeForms": "TEnumAsByte<enum EMixedStorage>",
                     "pdbMatchedTypeSizesBytes": "1", "propertyAnnotationSizeBytes": "1"})
        evidence["fieldUses"] = [direct, byte]
        evidence["contentSha256"] = canonical_hash({k: v for k, v in evidence.items() if k != "contentSha256"})
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.MixedStorage")
        self.assertEqual(group["status"], "applied")
        self.assertEqual(group["qualifiedDirectFieldUseCount"], 1)
        self.assertEqual(group["qualifiedByteBackedFieldUseCount"], 1)
        apply_plan(self.root, plan, apply=True)
        text = source.read_text(encoding="utf-8")
        self.assertIn("EMixedStorage Direct; // 0x0(0x4)", text)
        self.assertIn("T1ByteEnum<EMixedStorage> Byte; // 0x4(0x1)", text)

    def test_exact_byte_backed_tarray_element_is_repaired_with_native_enum(self) -> None:
        source = self.root / "ByteArray.hpp"
        source.write_text(
            "// Enum Fixture.ByteArray\n"
            "enum class EByteArray : uint8 { ByteArrayZero = 0, ByteArrayOne = 1, ByteArrayOther = 2, };\n"
            "struct FByteArrayOwner {\n"
            "\tTArray<EByteArray> Values; // 0x0(0x10)\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::ByteArray", "int32", True, 4,
                                            [("ByteArrayZero", 0), ("ByteArrayOne", 1), ("ByteArrayOther", 2)])
        evidence = self._direct_field_evidence(manifest, "Fixture.ByteArray", "ByteArray.hpp", 4, 16)
        row = evidence["fieldUses"][0]
        row.update({"containingType": "FByteArrayOwner", "memberName": "Values", "storageOffsetHex": "0x0",
                    "containerKind": "TArray", "sourceTypeOrExpression": "TArray<EByteArray> Values;",
                    "pdbMatchedTypeForms": "TArray<TEnumAsByte<enum ByteArray>,TSizedDefaultAllocator<32> >",
                    "pdbStorageSizeAgreement": "container_outer_size_only"})
        evidence["contentSha256"] = canonical_hash({k: v for k, v in evidence.items() if k != "contentSha256"})
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.ByteArray")
        self.assertEqual(group["status"], "applied")
        self.assertEqual(group["qualifiedByteBackedContainerUseCount"], 1)
        self.assertEqual(len(plan["fieldStorageEdits"]), 1)
        apply_plan(self.root, plan, apply=True)
        self.assertIn("TArray<T1ByteEnum<EByteArray>> Values; // 0x0(0x10)", source.read_text(encoding="utf-8"))
        self.assertEqual(apply_plan(self.root, plan, apply=True)["changedFiles"], 0)

    def test_exact_direct_tarray_preserves_native_element_representation(self) -> None:
        source = self.root / "DirectArray.hpp"
        source.write_text(
            "// Enum Fixture.DirectArray\n"
            "enum class EDirectArray : uint8 { DirectArrayZero = 0, DirectArrayOne = 1, DirectArrayOther = 2, };\n"
            "struct FDirectArrayOwner {\n"
            "\tTArray<EDirectArray> Values; // 0x0(0x10)\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::DirectArray", "int32", True, 4,
                                            [("DirectArrayZero", 0), ("DirectArrayOne", 1), ("DirectArrayOther", 2)])
        evidence = self._direct_field_evidence(manifest, "Fixture.DirectArray", "DirectArray.hpp", 4, 16)
        row = evidence["fieldUses"][0]
        row.update({"containingType": "FDirectArrayOwner", "memberName": "Values", "storageOffsetHex": "0x0",
                    "containerKind": "TArray", "sourceTypeOrExpression": "TArray<EDirectArray> Values;",
                    "pdbMatchedTypeForms": "TArray<enum DirectArray,TSizedDefaultAllocator<32> >",
                    "pdbStorageSizeAgreement": "container_outer_size_only"})
        evidence["contentSha256"] = canonical_hash({k: v for k, v in evidence.items() if k != "contentSha256"})
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.DirectArray")
        self.assertEqual(group["status"], "applied")
        self.assertEqual(group["qualifiedDirectContainerUseCount"], 1)
        self.assertFalse(plan["fieldStorageEdits"])

    def test_fresh_use_site_evidence_is_deterministic_source_bound_and_target_bound(self) -> None:
        source_name = "FreshUseSite.hpp"
        source = self.root / source_name
        source.write_text(
            "// Enum Fixture.FreshUseSite\n"
            "enum class EFreshUseSite : uint8 { FreshUseSiteZero = 0, FreshUseSiteOne = 1, };\n"
            "struct FFreshUseSiteOwner {\n"
            "\tEFreshUseSite Value; // 0x0(0x4)\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum(
            "Fixture::FreshUseSite", "int32", True, 4,
            [("FreshUseSiteZero", 0), ("FreshUseSiteOne", 1)],
        )
        raw_fields = (
            "kind\tudt\tmember\toffset\tsize\ttypeTag\ttypeName\n"
            "member\tFFreshUseSiteOwner\tValue\t0x0\t4\t12\tEFreshUseSite\n"
        )
        self.assertIn(("FFreshUseSiteOwner", "Value"), generated_field_owner_members(self.root))
        evidence, report = build_use_site_evidence(
            self.root, "Client", "TestFixture", manifest, raw_fields, "fixture-extractor-hash",
        )
        repeated, repeated_report = build_use_site_evidence(
            self.root, "Client", "TestFixture", manifest, raw_fields, "fixture-extractor-hash",
        )
        self.assertEqual(evidence, repeated)
        self.assertEqual(report, repeated_report)
        self.assertEqual(report["emittedFieldAnchorCount"], 1)
        self.assertEqual(evidence["fieldUses"][0]["pdbAnchorMatch"], "exact")
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(row for row in plan["datatypeGroups"] if row["identity"] == "Fixture.FreshUseSite")
        self.assertEqual(group["status"], "applied")

        source.write_text(source.read_text(encoding="utf-8") + "// stale source snapshot\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source provenance"):
            qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        with self.assertRaisesRegex(ValueError, "target"):
            build_use_site_evidence(self.root, "Server", "TestFixture", manifest,
                                    raw_fields, "fixture-extractor-hash")

    def test_missing_fresh_field_evidence_defers_the_dependent_group(self) -> None:
        source_name = "MissingFreshField.hpp"
        (self.root / source_name).write_text(
            "// Enum Fixture.MissingFreshField\n"
            "enum class EMissingFreshField : uint8 { MissingFreshFieldZero = 0, MissingFreshFieldOne = 1, };\n"
            "struct FMissingFreshFieldOwner {\n"
            "\tEMissingFreshField Value; // 0x0(0x4)\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum(
            "Fixture::MissingFreshField", "int32", True, 4,
            [("MissingFreshFieldZero", 0), ("MissingFreshFieldOne", 1)],
        )
        empty_fields = "kind\tudt\tmember\toffset\tsize\ttypeTag\ttypeName\n"
        evidence, report = build_use_site_evidence(
            self.root, "Client", "TestFixture", manifest, empty_fields, "fixture-extractor-hash",
        )
        self.assertEqual(report["nativeFieldRecordCount"], 0)
        self.assertFalse(evidence["fieldUses"])
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(row for row in plan["datatypeGroups"] if row["identity"] == "Fixture.MissingFreshField")
        self.assertEqual(group["status"], "deferred")

    def test_incomplete_native_field_marker_blocks_a_false_unique_anchor(self) -> None:
        (self.root / "IncompleteNativeField.hpp").write_text(
            "// Enum Fixture.IncompleteNativeField\n"
            "enum class EIncompleteNativeField : uint8 { IncompleteNativeFieldZero = 0, IncompleteNativeFieldOne = 1, };\n"
            "struct FIncompleteNativeFieldOwner {\n"
            "\tEIncompleteNativeField Value; // 0x0(0x4)\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum(
            "Fixture::IncompleteNativeField", "int32", True, 4,
            [("IncompleteNativeFieldZero", 0), ("IncompleteNativeFieldOne", 1)],
        )
        raw_fields = (
            "kind\tudt\tmember\toffset\tsize\ttypeTag\ttypeName\n"
            "member\tFIncompleteNativeFieldOwner\tValue\t0x0\t4\t12\tEIncompleteNativeField\n"
            "incomplete\tFIncompleteNativeFieldOwner\tValue\t\t\t\t\n"
        )
        evidence, report = build_use_site_evidence(
            self.root, "Client", "TestFixture", manifest, raw_fields, "fixture-extractor-hash",
        )
        self.assertEqual(report["incompleteNativeFieldRecordCount"], 1)
        self.assertEqual(report["incompleteNativeFieldUseCount"], 1)
        self.assertFalse(evidence["fieldUses"])
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(row for row in plan["datatypeGroups"] if row["identity"] == "Fixture.IncompleteNativeField")
        self.assertEqual(group["status"], "deferred")

    def test_native_field_records_reject_unavailable_or_defaulted_metadata(self) -> None:
        header = "kind\tudt\tmember\toffset\tsize\ttypeTag\ttypeName\n"
        values = ("member", "Owner", "Field", "0x0", "1", "11", "TEnumAsByte<EFixture>")
        self.assertEqual(len(_read_field_records(header + "\t".join(values) + "\n")), 1)

        fields = ("kind", "udt", "member", "offset", "size", "typeTag", "typeName")
        invalid_values = (("udt", ""), ("member", ""), ("offset", "-1"),
                          ("offset", "unknown"), ("size", "0"),
                          ("typeTag", "0"), ("typeName", ""))
        for field, value in invalid_values:
            with self.subTest(field=field, value=value):
                record = dict(zip(fields, values))
                record[field] = value
                row = "\t".join(record[key] for key in fields) + "\n"
                with self.assertRaises(ValueError):
                    _read_field_records(header + row)

    def test_field_extractor_checks_native_getters_enumeration_and_output(self) -> None:
        source = (SOURCE / "NativeFieldUseSiteExtract.cpp").read_text(encoding="utf-8")
        self.assertIn("type->get_symTag(&typeTag)) != S_OK", source)
        self.assertIn("type->get_length(&size)) != S_OK", source)
        self.assertIn("member->get_offset(&offset)) != S_OK", source)
        self.assertIn("result == S_FALSE && fetched == 0 && !*symbol", source)
        self.assertIn('"incomplete\\t"', source)
        self.assertIn("memberCandidates.find(memberName)", source)
        self.assertIn("output.flush()", source)
        self.assertIn("output.fail()", source)

    def test_pe_pair_provenance_strips_embedded_local_codeview_path(self) -> None:
        identity = {"guid": "fixture-guid", "age": 3}
        pe = {"codeview": [{**identity, "pdbPath": "redacted-build-root/game.pdb"}]}
        selected = _validate_pe_pair(pe, identity)
        self.assertEqual(selected, identity)
        self.assertNotIn("pdbPath", json.dumps(selected))

    def test_pe_identity_does_not_return_embedded_codeview_path(self) -> None:
        embedded_path = b"redacted-build-root/game.pdb\0"
        guid = uuid.uuid4()
        image = bytearray(0x500)
        image[:2] = b"MZ"
        struct.pack_into("<I", image, 0x3C, 0x80)
        image[0x80:0x84] = b"PE\0\0"
        struct.pack_into("<HHIIIHH", image, 0x84, 0x8664, 1, 0x12345678, 0, 0, 240, 0x22)
        optional = 0x98
        struct.pack_into("<H", image, optional, 0x20B)
        struct.pack_into("<II", image, optional + 112 + 6 * 8, 0x1000, 28)
        section = optional + 240
        image[section:section + 8] = b".rdata\0\0"
        struct.pack_into("<IIII", image, section + 8, 0x100, 0x1000, 0x100, 0x200)
        codeview_data = 0x220
        struct.pack_into("<IIHHIIII", image, 0x200, 0, 0, 0, 0, 2,
                         24 + len(embedded_path), 0x1020, codeview_data)
        image[codeview_data:codeview_data + 4] = b"RSDS"
        image[codeview_data + 4:codeview_data + 20] = guid.bytes_le
        struct.pack_into("<I", image, codeview_data + 20, 2)
        image[codeview_data + 24:codeview_data + 24 + len(embedded_path)] = embedded_path
        executable = self.root / "CodeViewPrivacyFixture.exe"
        executable.write_bytes(image)

        result = pe_identity(executable)
        serialized = json.dumps(result)
        self.assertNotIn("redacted-build-root", serialized)
        self.assertNotIn("pdbPath", serialized)
        self.assertEqual(result["codeview"], [{"guid": str(guid), "age": 2}])

    def test_tarray_requires_complete_default_allocator_type_and_exact_header_size(self) -> None:
        invalid_contracts = (
            ("TrailingArray", "TArray<enum TrailingArray,TSizedDefaultAllocator<32> > const", "16", "16"),
            ("AllocatorArray", "TArray<enum AllocatorArray,TFixedAllocator<32>>", "16", "16"),
            ("ExtraArgumentArray", "TArray<enum ExtraArgumentArray,TSizedDefaultAllocator<32>,FExtra>", "16", "16"),
            ("WrongSizeArray", "TArray<enum WrongSizeArray,TSizedDefaultAllocator<32>>", "24", "24"),
        )
        for suffix, native_form, native_size, property_size in invalid_contracts:
            with self.subTest(suffix=suffix):
                source_name = f"{suffix}.hpp"
                enum_name = f"E{suffix}"
                source = self.root / source_name
                source.write_text(
                    f"// Enum Fixture.{suffix}\n"
                    f"enum class {enum_name} : uint8 {{ {suffix}Zero = 0, {suffix}One = 1, }};\n"
                    f"struct F{suffix}Owner {{\n"
                    f"\tTArray<{enum_name}> Values; // 0x0(0x{int(property_size):X})\n"
                    "};\n",
                    encoding="utf-8",
                )
                manifest = self._manifest_with_enum(
                    f"Fixture::{suffix}", "int32", True, 4,
                    [(f"{suffix}Zero", 0), (f"{suffix}One", 1)],
                )
                evidence = self._direct_field_evidence(
                    manifest, f"Fixture.{suffix}", source_name, 4, int(property_size),
                )
                row = evidence["fieldUses"][0]
                row.update({
                    "containingType": f"F{suffix}Owner",
                    "memberName": "Values",
                    "storageOffsetHex": "0x0",
                    "containerKind": "TArray",
                    "sourceTypeOrExpression": f"TArray<{enum_name}> Values;",
                    "pdbMatchedTypeForms": native_form,
                    "pdbMatchedTypeSizesBytes": native_size,
                    "propertyAnnotationSizeBytes": property_size,
                    "pdbStorageSizeAgreement": "container_outer_size_only",
                })
                evidence["contentSha256"] = canonical_hash(
                    {key: value for key, value in evidence.items() if key != "contentSha256"}
                )
                plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
                group = next(item for item in plan["datatypeGroups"] if item["identity"] == f"Fixture.{suffix}")
                self.assertEqual(group["status"], "deferred")
                self.assertFalse(plan["fieldStorageEdits"])

    def test_unqualified_map_and_fixed_array_contracts_remain_deferred(self) -> None:
        (self.root / "UnsupportedContainers.hpp").write_text(
            "// Enum Fixture.UnsupportedContainers\n"
            "enum class EUnsupportedContainers : uint8 { UnsupportedContainersZero = 0, UnsupportedContainersOne = 1, };\n"
            "struct FUnsupportedContainersOwner {\n"
            "\tTMap<EUnsupportedContainers, int32> Lookup;\n"
            "\tEUnsupportedContainers Fixed[2];\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::UnsupportedContainers", "int32", True, 4,
                                            [("UnsupportedContainersZero", 0), ("UnsupportedContainersOne", 1)])
        evidence = self._direct_field_evidence(manifest, "Fixture.UnsupportedContainers", "UnsupportedContainers.hpp", 4, 16)
        evidence["fieldUses"] = []
        evidence["contentSha256"] = canonical_hash({k: v for k, v in evidence.items() if k != "contentSha256"})
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.UnsupportedContainers")
        self.assertEqual(group["status"], "deferred")
        self.assertFalse(plan["fieldStorageEdits"])

    def test_byte_backed_group_defers_if_another_enum_use_is_unsupported(self) -> None:
        source = self.root / "MixedUnsupported.hpp"
        source.write_text(
            "// Enum Fixture.MixedUnsupported\n"
            "enum class EMixedUnsupported : uint8 { MixedUnsupportedZero = 0, MixedUnsupportedOne = 1, };\n"
            "struct FMixedUnsupportedOwner {\n\tEMixedUnsupported Value;\n};\n"
            "inline EMixedUnsupported ReadMixedUnsupported() { return EMixedUnsupported::MixedUnsupportedOne; }\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::MixedUnsupported", "int32", True, 4,
                                            [("MixedUnsupportedZero", 0), ("MixedUnsupportedOne", 1)])
        evidence = self._direct_field_evidence(manifest, "Fixture.MixedUnsupported", "MixedUnsupported.hpp", 4, 1)
        evidence["fieldUses"][0]["pdbMatchedTypeForms"] = "TEnumAsByte<enum EMixedUnsupported>"
        evidence["fieldUses"][0]["sourceTypeOrExpression"] = "EMixedUnsupported Value;"
        evidence["contentSha256"] = canonical_hash({k: v for k, v in evidence.items() if k != "contentSha256"})
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.MixedUnsupported")
        self.assertEqual(group["status"], "deferred")
        self.assertFalse(plan["fieldStorageEdits"])

    def test_direct_field_anchor_cannot_qualify_a_changed_container_declaration(self) -> None:
        source = self.root / "ContainerField.hpp"
        source.write_text(
            "// Enum Fixture.ContainerField\n"
            "enum class EContainerField : uint8 { ContainerFieldZero = 0, ContainerFieldOne = 1, };\n"
            "struct FContainerFieldOwner {\n"
            "\tTArray<EContainerField> Values;\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::ContainerField", "int32", True, 4,
                                            [("ContainerFieldZero", 0), ("ContainerFieldOne", 1)])
        evidence = self._direct_field_evidence(manifest, "Fixture.ContainerField", "ContainerField.hpp", 4, 4)
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.ContainerField")
        self.assertEqual(group["status"], "deferred")
        self.assertEqual(group["qualifiedFieldUseCount"], 0)

    def test_direct_field_anchor_rejects_semantic_mutation_that_retains_its_substring(self) -> None:
        source = self.root / "StaticField.hpp"
        source.write_text(
            "// Enum Fixture.StaticField\n"
            "enum class EStaticField : uint32 { StaticFieldZero = 0, StaticFieldOne = 1, };\n"
            "struct FStaticFieldOwner {\n"
            "\tstatic EStaticField Value;\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::StaticField", "int32", True, 4,
                                            [("StaticFieldZero", 0), ("StaticFieldOne", 1)])
        evidence = self._direct_field_evidence(manifest, "Fixture.StaticField", "StaticField.hpp", 4, 4)
        self.assertIn("EStaticField Value;", source.read_text(encoding="utf-8"))
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.StaticField")
        self.assertEqual(group["status"], "deferred")

    def test_duplicate_or_missing_field_anchor_is_not_reused(self) -> None:
        source = self.root / "TwoFields.hpp"
        source.write_text(
            "// Enum Fixture.TwoFields\n"
            "enum class ETwoFields : uint32 { TwoFieldsZero = 0, TwoFieldsOne = 1, };\n"
            "struct FTwoFieldsFirst {\n"
            "\tETwoFields First;\n"
            "};\n"
            "struct FTwoFieldsSecond {\n"
            "\tETwoFields Second;\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::TwoFields", "int32", True, 4,
                                            [("TwoFieldsZero", 0), ("TwoFieldsOne", 1)])
        evidence = self._direct_field_evidence(manifest, "Fixture.TwoFields", "TwoFields.hpp", 4, 4)
        first = dict(evidence["fieldUses"][0])
        first["containingType"] = "FTwoFieldsFirst"
        first["memberName"] = "First"
        evidence["fieldUses"] = [first, dict(first)]
        evidence.pop("contentSha256")
        evidence["contentSha256"] = canonical_hash(evidence)
        duplicate_plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        duplicate_group = next(g for g in duplicate_plan["datatypeGroups"] if g["identity"] == "Fixture.TwoFields")
        self.assertEqual(duplicate_group["status"], "deferred")

        evidence["fieldUses"] = [first]
        evidence.pop("contentSha256")
        evidence["contentSha256"] = canonical_hash(evidence)
        missing_plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)
        missing_group = next(g for g in missing_plan["datatypeGroups"] if g["identity"] == "Fixture.TwoFields")
        self.assertEqual(missing_group["status"], "deferred")

    def test_stale_use_site_source_fingerprint_is_rejected(self) -> None:
        source = self.root / "StaleField.hpp"
        source.write_text(
            "// Enum Fixture.StaleField\n"
            "enum class EStaleField : uint32 { StaleFieldZero = 0, StaleFieldOne = 1, };\n"
            "struct FStaleFieldOwner {\n"
            "\tEStaleField Value;\n"
            "};\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::StaleField", "int32", True, 4,
                                            [("StaleFieldZero", 0), ("StaleFieldOne", 1)])
        evidence = self._direct_field_evidence(manifest, "Fixture.StaleField", "StaleField.hpp", 4, 4)
        source.write_text(source.read_text(encoding="utf-8") + "// edited after anchor requalification\n",
                          encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source provenance"):
            qualify_sdk(self.root, "Client", "TestFixture", manifest, evidence)

    def _direct_field_evidence(self, manifest: dict[str, object], identity: str, source_file: str,
                               line: int, storage_size: int) -> dict[str, object]:
        provenance = manifest["provenance"]
        if "pdbIdentity" not in provenance:
            provenance.update({"pdbIdentity": {"guid": "fixture-guid", "age": 1},
                               "pdbSha256": "fixture-pdb", "executableSha256": "fixture-exe"})
            manifest.pop("contentSha256")
            manifest["contentSha256"] = canonical_hash(manifest)
        evidence = {
            "format": USE_SITE_FORMAT,
            "schemaVersion": USE_SITE_SCHEMA_VERSION,
            "target": "Client",
            "gameBuildId": "TestFixture",
            "provenance": {key: provenance[key] for key in ("pdbIdentity", "pdbSha256", "executableSha256")},
            "sourceProvenance": {
                "sourceTreeSha256": _tree_fingerprint(current_file_hashes(self.root)),
                "sourceFileCount": len(current_file_hashes(self.root)),
                "qualificationMethod": "requalified-source-anchors-against-retained-pdb-fields",
            },
            "fieldUses": [{
                "target": "Client", "identity": identity, "sourceFile": source_file, "line": str(line),
                "useSiteKind": "aggregate_storage_field", "typeForm": "direct",
                "pdbAnchorMatch": "exact", "containerKind": "none",
                "containingType": "F" + identity.split(".")[-1].removeprefix("E") + "Owner",
                "memberName": "Value", "storageOffsetHex": "0x0",
                "arrayDimension": "", "sourceTypeOrExpression": "E" + identity.split(".")[-1] + " Value;",
                "pdbMatchedTypeForms": "E" + identity.split(".")[-1],
                "pdbMatchedTypeSizesBytes": str(storage_size),
                "propertyAnnotationSizeBytes": str(storage_size), "pdbStorageSizeAgreement": "yes",
            }],
        }
        evidence["contentSha256"] = canonical_hash(evidence)
        return evidence

    def test_forward_declaration_is_repaired_with_its_enum_definition(self) -> None:
        source = self.root / "Forwarded.hpp"
        source.write_text(
            "#include <cstdint>\n"
            "enum class EForwarded : std::uint8_t;\n"
            "// Enum Fixture.Forwarded\n"
            "enum class EForwarded : std::uint8_t { ForwardedZero = 0, ForwardedOne = 1, };\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::Forwarded", "int32", True, 4,
                                            [("ForwardedZero", 0), ("ForwardedOne", 1)])
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest)
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.Forwarded")
        self.assertEqual(group["status"], "applied")
        self.assertEqual(group["forwardDeclarationCount"], 1)
        apply_plan(self.root, plan, apply=True)
        text = source.read_text(encoding="utf-8")
        self.assertIn("enum class EForwarded : int32;", text)
        self.assertIn("enum class EForwarded : int32 {", text)

    def test_native_signed_char_value_is_restored_with_its_base_type(self) -> None:
        source = self.root / "NativeChar.hpp"
        source.write_text(
            "// Enum Fixture.NativeChar\n"
            "enum class ENativeChar : uint8 { NativeCharValid = 0, NativeCharOther = 1, NativeCharInvalid = 18446744073709551615ull, };\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::NativeChar", "char", True, 1,
                                            [("NativeCharValid", 0), ("NativeCharOther", 1),
                                             ("NativeCharInvalid", -1)])
        plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, plain_char_mode="signed")
        group = next(item for item in plan["datatypeGroups"] if item["identity"] == "Fixture.NativeChar")
        self.assertEqual(group["status"], "applied")
        self.assertEqual(plan["targetConfiguration"], {"plainCharMode": "signed", "plainCharSignedContract": True})
        with self.assertRaisesRegex(ValueError, "plain-char configuration"):
            apply_plan(self.root, plan, apply=True)
        apply_plan(self.root, plan, apply=True, plain_char_mode="signed")
        text = source.read_text(encoding="utf-8")
        self.assertIn("ENativeChar : char", text)
        self.assertIn("NativeCharInvalid = -1", text)

    def test_absent_or_unsigned_plain_char_contract_defers_native_char_group(self) -> None:
        source = self.root / "NativeCharDeferred.hpp"
        source.write_text(
            "// Enum Fixture.NativeChar\n"
            "enum class ENativeChar : uint8 { NativeCharValid = 0, NativeCharOther = 1, NativeCharInvalid = 18446744073709551615ull, };\n",
            encoding="utf-8",
        )
        manifest = self._manifest_with_enum("Fixture::NativeChar", "char", True, 1,
                                            [("NativeCharValid", 0), ("NativeCharOther", 1),
                                             ("NativeCharInvalid", -1)])
        for mode in ("unknown", "unsigned"):
            with self.subTest(mode=mode):
                plan = qualify_sdk(self.root, "Client", "TestFixture", manifest, plain_char_mode=mode)
                group = next(item for item in plan["datatypeGroups"]
                             if item["identity"] == "Fixture.NativeChar")
                self.assertEqual(group["status"], "deferred")
                self.assertTrue(any("signed-char target contract" in blocker for blocker in group["blockers"]))
                self.assertFalse(any(action.get("datatypeGroupId") == group["groupId"]
                                     and action["kind"] == "correct-underlying"
                                     and not action.get("deferred") for action in plan["actions"]))
                self.assertTrue(any(item["kind"] == "numeric-correction"
                                    and item["declarationId"] == group["declarationId"]
                                    for item in plan["deferred"]))

    def test_incomplete_datatype_group_is_rejected_before_source_changes(self) -> None:
        plan = copy.deepcopy(self.plan)
        group = next(item for item in plan["datatypeGroups"]
                     if item["identity"] == "Fixture.PrefixAndNumeric")
        plan["actions"] = [action for action in plan["actions"]
                           if not (action["kind"] == "correct-underlying"
                                   and action.get("datatypeGroupId") == group["groupId"])]
        plan.pop("contentSha256")
        plan["contentSha256"] = canonical_hash(plan)
        before = (self.root / "GeneratedEnumFixture.hpp").read_bytes()
        with self.assertRaisesRegex(ValueError, "incomplete datatype correction group"):
            apply_plan(self.root, plan, apply=True)
        self.assertEqual((self.root / "GeneratedEnumFixture.hpp").read_bytes(), before)

    def _manifest_with_enum(self, name: str, type_name: str, signed: bool, size: int,
                            members: list[tuple[str, int]]) -> dict[str, object]:
        """Append one complete, target-bound enum record for a source-use fixture."""
        manifest = copy.deepcopy(self.manifest)
        record = copy.deepcopy(next(item for item in manifest["nativeEnums"]
                                    if item["name"] == "Fixture::Plain"))
        record["name"] = name
        record["uniqueName"] = f".?AW4{name.split('::')[-1]}@Fixture@@"
        record["recordTypeIndex"] = "0x7f01"
        record["recordTypeIndices"] = ["0x7f01"]
        record["underlying"] = {"type": type_name, "size": size, "signed": signed, "typeIndex": "0x74"}
        record["members"] = [{"attributes": 3, "name": member_name, "numericLeaf": "small", "value": str(value)}
                              for member_name, value in members]
        record["memberCountDeclared"] = len(members)
        record["memberCountExtracted"] = len(members)
        record["complete"] = True
        record["forwardReference"] = False
        manifest["nativeEnums"].append(record)
        manifest["provenance"].setdefault("pdbIdentity", {"guid": "fixture-guid", "age": 1})
        manifest["provenance"].setdefault("pdbSha256", "fixture-pdb")
        manifest["provenance"].setdefault("executableSha256", "fixture-exe")
        for count_name in ("enumRecordCount", "uniqueEnumRecordCount", "completeRecordCount"):
            if count_name in manifest["provenance"]:
                manifest["provenance"][count_name] += 1
        manifest.pop("contentSha256")
        manifest["contentSha256"] = canonical_hash(manifest)
        return manifest

    def test_stale_source_and_wrong_target_are_rejected(self) -> None:
        path = self.root / "GeneratedEnumFixture.hpp"
        path.write_bytes(path.read_bytes() + b"\n// stale\n")
        with self.assertRaisesRegex(ValueError, "does not match"):
            apply_plan(self.root, self.plan, apply=True)
        with self.assertRaisesRegex(ValueError, "target"):
            validate_native_manifest(self.manifest, "Server", "TestFixture")
        tampered = copy.deepcopy(self.manifest)
        tampered["nativeEnums"][0]["name"] = "ChangedName"
        with self.assertRaisesRegex(ValueError, "content hash"):
            validate_native_manifest(tampered, "Client", "TestFixture")

    def test_utf8_bom_crlf_and_unrelated_comment_text_are_preserved(self) -> None:
        self.root.joinpath("GeneratedEnumFixture.hpp").write_bytes(
            b"\xef\xbb\xbf" + (FIXTURES / "GeneratedEnumFixture.hpp").read_bytes().replace(b"\n", b"\r\n")
        )
        plan = qualify_sdk(self.root, "Client", "TestFixture", self.manifest)
        apply_plan(self.root, plan, apply=True)
        raw = (self.root / "GeneratedEnumFixture.hpp").read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        body = raw[3:]
        self.assertNotIn(b"\n", body.replace(b"\r\n", b""))
        self.assertIn(b'"EPrefixStyle::A"', body)
        self.assertIn(b"// Generated-header declarations", body)

    def test_source_parser_ignores_enum_like_text_in_comments_and_strings(self) -> None:
        sample = self.root / "ParserFixture.hpp"
        sample.write_text(
            '// enum class CommentOnly { Fake=0 };\n'
            'const char* text = "enum class StringOnly { Fake=0 };";\n'
            'enum class Actual : std::uint8_t { First=2, Next, };\n',
            encoding="utf-8",
        )
        _, _, declarations = parse_source(sample, self.root)
        self.assertEqual([declaration.name for declaration in declarations], ["Actual"])
        self.assertEqual([(member.name, member.value) for member in declarations[0].members], [("First", 2), ("Next", 3)])

    def _members_by_identity(self) -> dict[str, dict[str, dict[str, object]]]:
        """Return fixture member rows indexed by native package identity and name."""
        return {declaration["identity"]: {member["generatedName"]: member for member in declaration["members"]}
                for declaration in self.plan["declarations"]}


if __name__ == "__main__":
    unittest.main(verbosity=2)

