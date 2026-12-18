// NativeEnumExtract.cpp
// Extract native enum symbols through registration-free Visual Studio DIA.
// The JSON-lines output is diagnostic evidence; CodeView records provide completeness.
#define WIN32_LEAN_AND_MEAN
#include <Windows.h>
#include <dia2.h>
#include <diacreate.h>
#include <cvconst.h>
#include <oleauto.h>
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <iomanip>
#include <sstream>
#include <string>
#include <vector>

#pragma comment(lib, "ole32.lib")
#pragma comment(lib, "oleaut32.lib")
#pragma comment(lib, "diaguids.lib")

/** Extracts DIA enum symbols from one PDB whose RSDS identity is supplied by its PE. */
class NativeEnumExtractor {
public:
    /** Validates the PDB and writes its enum symbols as JSON lines. */
    static int Run(int argc, wchar_t** argv);

private:
    /** Releases DIA interfaces owned by this extraction session. */
    ~NativeEnumExtractor();

    /** Converts a Windows wide string to UTF-8. */
    static std::string ToUtf8(const wchar_t* value);

    /** Escapes UTF-8 text for a JSON string value. */
    static std::string EscapeJson(const std::string& value);

    /** Converts a DIA BSTR to UTF-8 and releases the BSTR. */
    static std::string ConsumeBstr(BSTR value);

    /** Reads one DIA symbol name, returning empty when DIA has no name. */
    static std::string ReadName(IDiaSymbol* symbol);

    /** Serializes an integer VARIANT without floating-point conversion. */
    static std::string FormatValue(const VARIANT& value, std::string& variantType);

    /** Builds the lexical parent path for a DIA symbol. */
    static std::string ReadParentName(IDiaSymbol* symbol);

    /** Formats a failing HRESULT as a stable hexadecimal value. */
    static std::string FormatHresult(HRESULT result);

    /** Formats a GUID using Windows canonical text form. */
    static std::string FormatGuid(const GUID& guid);

    /** Parses a braced or unbraced GUID argument. */
    static bool ParseGuid(const wchar_t* text, GUID& guid);

    /** Writes all constant children of one enum symbol. */
    static HRESULT WriteEnum(IDiaSymbol* symbol);

    /** Writes one complete DIA enum row as JSON-lines output. */
    static HRESULT WriteEnumJson(const std::string& name, const std::string& qualifiedName,
        DWORD symbolId, HRESULT scopedResult, BOOL scoped, HRESULT lengthResult,
        ULONGLONG storageBytes, HRESULT baseResult, DWORD baseType,
        const std::string& baseName, ULONGLONG baseBytes, BOOL nested,
        const std::vector<std::string>& members);

    /** Serializes one enum child constant and releases the symbol. */
    static void WriteMember(IDiaSymbol* member, std::vector<std::string>& members);

    /** Opens the DIA source and validates the expected PDB GUID and age. */
    int Extract(const wchar_t* diaPath, const wchar_t* pdbPath, const GUID& expected, DWORD age);

    /** Enumerates enum symbols after the PDB validation succeeds. */
    HRESULT EnumerateEnums();

    /** Writes the validated PDB GUID and age as the first JSON line. */
    void WriteIdentity();

    /** Owns the DIA interfaces opened for one validated PDB. */
    IDiaDataSource* _source = nullptr;
    IDiaSession* _session = nullptr;
    IDiaSymbol* _global = nullptr;
    IDiaEnumSymbols* _enums = nullptr;
};

NativeEnumExtractor::~NativeEnumExtractor() {
    if (_enums) _enums->Release();
    if (_global) _global->Release();
    if (_session) _session->Release();
    if (_source) _source->Release();
}

std::string NativeEnumExtractor::ToUtf8(const wchar_t* value) {
    if (!value) return {};
    const int count = WideCharToMultiByte(CP_UTF8, 0, value, -1, nullptr, 0, nullptr, nullptr);
    if (count <= 1) return {};
    std::string result(static_cast<size_t>(count), '\0');
    WideCharToMultiByte(CP_UTF8, 0, value, -1, result.data(), count, nullptr, nullptr);
    result.resize(static_cast<size_t>(count - 1));
    return result;
}

std::string NativeEnumExtractor::EscapeJson(const std::string& value) {
    std::ostringstream output;
    output << '"';
    for (unsigned char character : value) {
        switch (character) {
        case '"': output << "\\\""; break;
        case '\\': output << "\\\\"; break;
        case '\n': output << "\\n"; break;
        case '\r': output << "\\r"; break;
        case '\t': output << "\\t"; break;
        default:
            if (character < 0x20) {
                output << "\\u" << std::hex << std::setw(4) << std::setfill('0')
                       << static_cast<unsigned>(character) << std::dec;
            } else {
                output << static_cast<char>(character);
            }
        }
    }
    output << '"';
    return output.str();
}

std::string NativeEnumExtractor::ConsumeBstr(BSTR value) {
    if (!value) return {};
    std::string result = ToUtf8(value);
    SysFreeString(value);
    return result;
}

std::string NativeEnumExtractor::ReadName(IDiaSymbol* symbol) {
    BSTR value = nullptr;
    if (FAILED(symbol->get_name(&value))) return {};
    return ConsumeBstr(value);
}

std::string NativeEnumExtractor::FormatValue(const VARIANT& value, std::string& variantType) {
    std::ostringstream output;
    switch (value.vt) {
    case VT_I1: variantType = "I1"; output << static_cast<int>(value.cVal); break;
    case VT_UI1: variantType = "UI1"; output << static_cast<unsigned>(value.bVal); break;
    case VT_I2: variantType = "I2"; output << value.iVal; break;
    case VT_UI2: variantType = "UI2"; output << value.uiVal; break;
    case VT_I4: case VT_INT: variantType = "I4"; output << value.lVal; break;
    case VT_UI4: case VT_UINT: variantType = "UI4"; output << value.ulVal; break;
    case VT_I8: variantType = "I8"; output << value.llVal; break;
    case VT_UI8: variantType = "UI8"; output << value.ullVal; break;
    default: variantType = "UNSUPPORTED_" + std::to_string(value.vt); return {};
    }
    return output.str();
}

std::string NativeEnumExtractor::ReadParentName(IDiaSymbol* symbol) {
    std::vector<std::string> components;
    IDiaSymbol* current = symbol;
    current->AddRef();
    for (unsigned depth = 0; depth < 128; ++depth) {
        IDiaSymbol* parent = nullptr;
        const HRESULT result = current->get_lexicalParent(&parent);
        current->Release();
        current = nullptr;
        if (FAILED(result) || !parent) break;
        DWORD tag = SymTagNull;
        parent->get_symTag(&tag);
        if (tag == SymTagExe) { parent->Release(); break; }
        if (tag != SymTagCompiland && tag != SymTagCompilandDetails) {
            std::string name = ReadName(parent);
            if (!name.empty()) components.push_back(name);
        }
        current = parent;
    }
    if (current) current->Release();
    std::reverse(components.begin(), components.end());
    std::ostringstream output;
    for (const std::string& component : components) output << component << "::";
    return output.str();
}

std::string NativeEnumExtractor::FormatHresult(HRESULT result) {
    std::ostringstream output;
    output << "0x" << std::hex << std::uppercase << static_cast<unsigned long>(result);
    return output.str();
}

std::string NativeEnumExtractor::FormatGuid(const GUID& guid) {
    wchar_t buffer[40]{};
    StringFromGUID2(guid, buffer, 40);
    return ToUtf8(buffer);
}

bool NativeEnumExtractor::ParseGuid(const wchar_t* text, GUID& guid) {
    return text && CLSIDFromString(text, &guid) == S_OK;
}

void NativeEnumExtractor::WriteMember(IDiaSymbol* member, std::vector<std::string>& members) {
    DWORD dataKind = 0;
    DWORD locationType = 0;
    member->get_dataKind(&dataKind);
    member->get_locationType(&locationType);
    if (dataKind == DataIsConstant || locationType == LocIsConstant) {
        const std::string name = ReadName(member);
        VARIANT value;
        VariantInit(&value);
        std::string variantType;
        std::string decimal;
        const HRESULT valueResult = member->get_value(&value);
        if (SUCCEEDED(valueResult)) decimal = FormatValue(value, variantType);
        VariantClear(&value);
        DWORD memberId = 0;
        member->get_symIndexId(&memberId);
        std::ostringstream output;
        output << "{\"name\":" << EscapeJson(name) << ",\"value\":" << EscapeJson(decimal)
               << ",\"variantType\":" << EscapeJson(variantType) << ",\"symIndexId\":" << memberId
               << ",\"dataKind\":" << dataKind << ",\"locationType\":" << locationType
               << ",\"valueRead\":" << (SUCCEEDED(valueResult) ? "true" : "false") << "}";
        members.push_back(output.str());
    }
    member->Release();
}

HRESULT NativeEnumExtractor::WriteEnum(IDiaSymbol* symbol) {
    const std::string name = ReadName(symbol);
    const std::string qualifiedName = ReadParentName(symbol) + name;
    DWORD symbolId = 0;
    symbol->get_symIndexId(&symbolId);
    BOOL scoped = FALSE;
    const HRESULT scopedResult = symbol->get_scoped(&scoped);
    ULONGLONG storageBytes = 0;
    const HRESULT lengthResult = symbol->get_length(&storageBytes);
    IDiaSymbol* base = nullptr;
    const HRESULT baseResult = symbol->get_type(&base);
    DWORD baseType = 0;
    std::string baseName;
    ULONGLONG baseBytes = 0;
    if (SUCCEEDED(baseResult) && base) {
        base->get_baseType(&baseType);
        baseName = ReadName(base);
        base->get_length(&baseBytes);
        base->Release();
    }
    IDiaEnumSymbols* children = nullptr;
    const HRESULT childrenResult = symbol->findChildren(SymTagData, nullptr, nsNone, &children);
    std::vector<std::string> members;
    if (SUCCEEDED(childrenResult) && children) {
        ULONG fetched = 0;
        IDiaSymbol* member = nullptr;
        while (children->Next(1, &member, &fetched) == S_OK && fetched == 1) WriteMember(member, members);
        children->Release();
    }
    BOOL nested = FALSE;
    symbol->get_nested(&nested);
    return WriteEnumJson(name, qualifiedName, symbolId, scopedResult, scoped, lengthResult,
                         storageBytes, baseResult, baseType, baseName, baseBytes, nested, members);
}

/** Writes a DIA enum JSON row; separated so the symbol reader stays focused. */
HRESULT NativeEnumExtractor::WriteEnumJson(const std::string& name, const std::string& qualifiedName,
    DWORD symbolId, HRESULT scopedResult, BOOL scoped, HRESULT lengthResult, ULONGLONG storageBytes,
    HRESULT baseResult, DWORD baseType, const std::string& baseName, ULONGLONG baseBytes,
    BOOL nested, const std::vector<std::string>& members) {
    std::ostringstream output;
    output << "{\"kind\":\"enum\",\"name\":" << EscapeJson(name)
           << ",\"qualifiedName\":" << EscapeJson(qualifiedName) << ",\"symIndexId\":" << symbolId
           << ",\"diaScopedProperty\":" << (SUCCEEDED(scopedResult) ? (scoped ? "true" : "false") : "null")
           << ",\"nested\":" << (nested ? "true" : "false")
           << ",\"storageBytes\":" << (SUCCEEDED(lengthResult) ? std::to_string(storageBytes) : "null")
           << ",\"underlyingBaseTypeCode\":" << (SUCCEEDED(baseResult) ? std::to_string(baseType) : "null")
           << ",\"underlyingTypeName\":" << EscapeJson(baseName)
           << ",\"underlyingStorageBytes\":" << (SUCCEEDED(baseResult) ? std::to_string(baseBytes) : "null")
           << ",\"reportedMemberCount\":" << members.size() << ",\"members\":[";
    for (size_t index = 0; index < members.size(); ++index) {
        if (index) output << ',';
        output << members[index];
    }
    output << "],\"recordCompleteness\":\"DIA enum symbol enumerated; use CodeView forward-reference metadata for completeness\"}";
    std::puts(output.str().c_str());
    return S_OK;
}

int NativeEnumExtractor::Run(int argc, wchar_t** argv) {
    if (argc != 5) {
        std::fwprintf(stderr, L"usage: NativeEnumExtract.exe <absolute-msdia140.dll> <pdb> <expected-guid> <expected-age>\n");
        return 2;
    }
    GUID expected{};
    if (!ParseGuid(argv[3], expected)) return 2;
    const DWORD age = static_cast<DWORD>(_wcstoui64(argv[4], nullptr, 10));
    const HRESULT initResult = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (FAILED(initResult)) { std::fprintf(stderr, "CoInitializeEx: %s\n", FormatHresult(initResult).c_str()); return 3; }
    NativeEnumExtractor extractor;
    const int result = extractor.Extract(argv[1], argv[2], expected, age);
    CoUninitialize();
    return result;
}

/** Opens DIA, validates PDB identity and enumerates top-level enum symbols. */
int NativeEnumExtractor::Extract(const wchar_t* diaPath, const wchar_t* pdbPath,
    const GUID& expected, DWORD age) {
    HRESULT result = NoRegCoCreate(diaPath, CLSID_DiaSource, IID_IDiaDataSource,
                                   reinterpret_cast<void**>(&_source));
    if (FAILED(result)) { std::fprintf(stderr, "NoRegCoCreate: %s\n", FormatHresult(result).c_str()); return 4; }
    GUID expectedGuid = expected;
    result = _source->loadAndValidateDataFromPdb(pdbPath, &expectedGuid, 0, age);
    if (FAILED(result)) { std::fprintf(stderr, "loadAndValidateDataFromPdb: %s\n", FormatHresult(result).c_str()); return 5; }
    result = _source->openSession(&_session);
    if (FAILED(result)) { std::fprintf(stderr, "openSession: %s\n", FormatHresult(result).c_str()); return 6; }
    result = _session->get_globalScope(&_global);
    if (FAILED(result)) { std::fprintf(stderr, "get_globalScope: %s\n", FormatHresult(result).c_str()); return 7; }
    WriteIdentity();
    return EnumerateEnums();
}

void NativeEnumExtractor::WriteIdentity() {
    GUID guid{};
    DWORD age = 0;
    _global->get_guid(&guid);
    _global->get_age(&age);
    std::printf("{\"kind\":\"pdb\",\"guid\":%s,\"age\":%lu,\"validation\":\"DIA loadAndValidateDataFromPdb succeeded\"}\n",
                EscapeJson(FormatGuid(guid)).c_str(), age);
}

/** Enumerates and serializes DIA enum symbols from the global scope. */
HRESULT NativeEnumExtractor::EnumerateEnums() {
    HRESULT result = _global->findChildren(SymTagEnum, nullptr, nsNone, &_enums);
    if (FAILED(result)) return result;
    ULONG fetched = 0;
    IDiaSymbol* symbol = nullptr;
    unsigned long enumCount = 0;
    HRESULT nextResult = S_OK;
    while ((nextResult = _enums->Next(1, &symbol, &fetched)) == S_OK && fetched == 1) {
        ++enumCount;
        const HRESULT enumResult = WriteEnum(symbol);
        symbol->Release();
        if (FAILED(enumResult)) return enumResult;
    }
    if (FAILED(nextResult)) return nextResult;
    std::fprintf(stderr, "extracted DIA enum records: %lu\n", enumCount);
    return S_OK;
}

/** Required Windows console entry point for this standalone offline utility. */
int wmain(int argc, wchar_t** argv) {
    return NativeEnumExtractor::Run(argc, argv);
}
