// Extract native UDT field type forms through registration-free Visual Studio DIA.
#define WIN32_LEAN_AND_MEAN
#include <Windows.h>
#include <dia2.h>
#include <diacreate.h>
#include <oleauto.h>
#include <algorithm>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <string>
#include <utility>
#include <vector>

#pragma comment(lib, "ole32.lib")
#pragma comment(lib, "oleaut32.lib")
#pragma comment(lib, "diaguids.lib")

/** Extracts exact native field anchors for generated enum names from one validated PDB. */
class NativeFieldUseSiteExtractor {
public:
    /** Validates the PDB and optionally writes filtered UDT field records as TSV. */
    static int Run(int argc, wchar_t** argv);

private:
    /** Releases DIA interfaces owned by this extraction session. */
    ~NativeFieldUseSiteExtractor();

    /** Reads a required DIA symbol name and releases its BSTR. */
    static HRESULT ReadName(IDiaSymbol* symbol, std::wstring& name);

    /** Converts a wide string to UTF-8. */
    static std::string ToUtf8(const std::wstring& value);

    /** Escapes tabular fields without adding local path data. */
    static std::string EscapeTsv(const std::string& value);

    /** Reads generated enum short names from the UTF-8 name list. */
    static bool ReadNames(const std::filesystem::path& path, std::set<std::wstring>& names);

    /** Writes direct data-member records whose DIA type names contain an enum candidate. */
    HRESULT WriteFields(const std::set<std::wstring>& names,
                        const std::map<std::wstring, std::set<std::wstring>>& candidates,
                        std::ofstream& output);

    /** Writes one member when its native type contains a whole enum identifier. */
    static HRESULT WriteMember(IDiaSymbol* member, IDiaSymbol* type,
                               const std::wstring& ownerName, const std::wstring& memberName,
                               const std::set<std::wstring>& names, std::ofstream& output,
                               unsigned long& matchedCount);

    /** Writes a non-anchor marker so a source use cannot be mistaken for a unique match. */
    static HRESULT WriteIncompleteMember(const std::wstring& ownerName,
                                         const std::wstring& memberName,
                                         std::ofstream& output);

    /** Enumerates one UDT's members and fails if DIA cannot complete the scan. */
    HRESULT WriteUdtFields(IDiaSymbol* udt, const std::wstring& ownerName,
                           const std::set<std::wstring>& memberCandidates,
                           const std::set<std::wstring>& names,
                           std::ofstream& output, unsigned long& memberCount,
                           unsigned long& matchedCount);

    /** Reads one enumerator result, distinguishing S_FALSE exhaustion from errors. */
    static HRESULT FetchNext(IDiaEnumSymbols* symbols, IDiaSymbol** symbol, bool& hasSymbol);

    /** Reports a non-sensitive DIA operation and its HRESULT. */
    static HRESULT ReportFailure(const wchar_t* operation, HRESULT result);

    /** Reads generated source owner/member candidates from a UTF-8 TSV file. */
    static bool ReadFieldCandidates(const std::filesystem::path& path,
                                    std::map<std::wstring, std::set<std::wstring>>& candidates);

    /** Owns the DIA interfaces opened for this validated PDB. */
    IDiaDataSource* _source = nullptr;
    IDiaSession* _session = nullptr;
    IDiaSymbol* _global = nullptr;
};

NativeFieldUseSiteExtractor::~NativeFieldUseSiteExtractor() {
    if (_global) _global->Release();
    if (_session) _session->Release();
    if (_source) _source->Release();
}

std::string NativeFieldUseSiteExtractor::ToUtf8(const std::wstring& value) {
    if (value.empty()) return {};
    const int size = WideCharToMultiByte(CP_UTF8, 0, value.data(), static_cast<int>(value.size()),
                                         nullptr, 0, nullptr, nullptr);
    if (size <= 0) return {};
    std::string result(static_cast<size_t>(size), '\0');
    WideCharToMultiByte(CP_UTF8, 0, value.data(), static_cast<int>(value.size()),
                        result.data(), size, nullptr, nullptr);
    return result;
}

HRESULT NativeFieldUseSiteExtractor::ReadName(IDiaSymbol* symbol, std::wstring& name) {
    if (!symbol) return E_POINTER;
    BSTR value = nullptr;
    const HRESULT result = symbol->get_name(&value);
    if (result != S_OK) {
        if (value) SysFreeString(value);
        return FAILED(result) ? result : E_UNEXPECTED;
    }
    if (!value) return E_UNEXPECTED;
    name.assign(value, SysStringLen(value));
    SysFreeString(value);
    return name.empty() ? E_UNEXPECTED : S_OK;
}

HRESULT NativeFieldUseSiteExtractor::ReportFailure(const wchar_t* operation, HRESULT result) {
    std::fwprintf(stderr, L"%ls failed: 0x%08X\n", operation, static_cast<unsigned int>(result));
    return result;
}

HRESULT NativeFieldUseSiteExtractor::WriteIncompleteMember(const std::wstring& ownerName,
                                                             const std::wstring& memberName,
                                                             std::ofstream& output) {
    const std::string ownerUtf8 = ToUtf8(ownerName);
    const std::string memberUtf8 = ToUtf8(memberName);
    if (ownerUtf8.empty() || memberUtf8.empty()) {
        return ReportFailure(L"WideCharToMultiByte(incomplete field identity)", E_UNEXPECTED);
    }
    output << "incomplete\t" << EscapeTsv(ownerUtf8) << '\t'
           << EscapeTsv(memberUtf8) << "\t\t\t\t\n";
    if (!output) return ReportFailure(L"incomplete field marker write", HRESULT_FROM_WIN32(ERROR_WRITE_FAULT));
    return S_OK;
}

std::string NativeFieldUseSiteExtractor::EscapeTsv(const std::string& value) {
    std::string result;
    for (char character : value) {
        if (character == '\\') result += "\\\\";
        else if (character == '\t') result += "\\t";
        else if (character == '\n') result += "\\n";
        else if (character == '\r') result += "\\r";
        else result += character;
    }
    return result;
}

HRESULT NativeFieldUseSiteExtractor::WriteMember(IDiaSymbol* member, IDiaSymbol* type,
                                                  const std::wstring& ownerName,
                                                  const std::wstring& memberName,
                                                  const std::set<std::wstring>& names,
                                                  std::ofstream& output, unsigned long& matchedCount) {
    std::wstring typeName;
    HRESULT result = ReadName(type, typeName);
    if (FAILED(result)) {
        std::fwprintf(stderr, L"Native field type name unavailable; its owner/member anchor is blocked: 0x%08X\n",
                      static_cast<unsigned int>(result));
        return WriteIncompleteMember(ownerName, memberName, output);
    }
    std::wstring matchedName;
    for (const std::wstring& candidate : names) {
        size_t position = typeName.find(candidate);
        while (position != std::wstring::npos) {
            const size_t end = position + candidate.size();
            const bool leftBoundary = position == 0 || !((typeName[position - 1] >= L'A' && typeName[position - 1] <= L'Z')
                || (typeName[position - 1] >= L'a' && typeName[position - 1] <= L'z')
                || (typeName[position - 1] >= L'0' && typeName[position - 1] <= L'9') || typeName[position - 1] == L'_');
            const bool rightBoundary = end == typeName.size() || !((typeName[end] >= L'A' && typeName[end] <= L'Z')
                || (typeName[end] >= L'a' && typeName[end] <= L'z')
                || (typeName[end] >= L'0' && typeName[end] <= L'9') || typeName[end] == L'_');
            if (leftBoundary && rightBoundary && candidate.size() > matchedName.size()) matchedName = candidate;
            position = typeName.find(candidate, position + 1);
        }
    }
    if (matchedName.empty()) return S_OK;

    DWORD typeTag = SymTagNull;
    LONG offset = -1;
    ULONGLONG size = 0;
    if ((result = type->get_symTag(&typeTag)) != S_OK || typeTag == SymTagNull) {
        std::fwprintf(stderr, L"Native field type tag unavailable; its owner/member anchor is blocked: 0x%08X\n",
                      static_cast<unsigned int>(FAILED(result) ? result : E_UNEXPECTED));
        return WriteIncompleteMember(ownerName, memberName, output);
    }
    if ((result = type->get_length(&size)) != S_OK || size == 0) {
        std::fwprintf(stderr, L"Native field type size unavailable; its owner/member anchor is blocked: 0x%08X\n",
                      static_cast<unsigned int>(FAILED(result) ? result : E_UNEXPECTED));
        return WriteIncompleteMember(ownerName, memberName, output);
    }
    if ((result = member->get_offset(&offset)) != S_OK || offset < 0) {
        std::fwprintf(stderr, L"Native field offset unavailable; its owner/member anchor is blocked: 0x%08X\n",
                      static_cast<unsigned int>(FAILED(result) ? result : E_UNEXPECTED));
        return WriteIncompleteMember(ownerName, memberName, output);
    }

    const std::string ownerUtf8 = ToUtf8(ownerName);
    const std::string memberUtf8 = ToUtf8(memberName);
    const std::string typeUtf8 = ToUtf8(typeName);
    if (ownerUtf8.empty()) return ReportFailure(L"WideCharToMultiByte(owner)", E_UNEXPECTED);
    if (memberUtf8.empty()) return ReportFailure(L"WideCharToMultiByte(member)", E_UNEXPECTED);
    if (typeUtf8.empty()) return ReportFailure(L"WideCharToMultiByte(type)", E_UNEXPECTED);
    output << "member\t" << EscapeTsv(ownerUtf8) << '\t'
           << EscapeTsv(memberUtf8) << "\t0x" << std::hex << offset << std::dec
           << '\t' << size << '\t' << typeTag << '\t' << EscapeTsv(typeUtf8) << '\n';
    if (!output) return ReportFailure(L"field evidence stream write", HRESULT_FROM_WIN32(ERROR_WRITE_FAULT));
    ++matchedCount;
    return S_OK;
}

HRESULT NativeFieldUseSiteExtractor::FetchNext(IDiaEnumSymbols* symbols, IDiaSymbol** symbol,
                                                bool& hasSymbol) {
    hasSymbol = false;
    *symbol = nullptr;
    ULONG fetched = 0;
    const HRESULT result = symbols->Next(1, symbol, &fetched);
    if (result == S_FALSE && fetched == 0 && !*symbol) return S_OK;
    if (result != S_OK || fetched != 1 || !*symbol) {
        if (*symbol) (*symbol)->Release();
        *symbol = nullptr;
        return FAILED(result) ? result : E_UNEXPECTED;
    }
    hasSymbol = true;
    return S_OK;
}

HRESULT NativeFieldUseSiteExtractor::WriteUdtFields(
    IDiaSymbol* udt, const std::wstring& ownerName,
    const std::set<std::wstring>& memberCandidates,
    const std::set<std::wstring>& names, std::ofstream& output,
    unsigned long& memberCount, unsigned long& matchedCount) {
    IDiaEnumSymbols* members = nullptr;
    HRESULT result = udt->findChildren(SymTagData, nullptr, nsNone, &members);
    if (result == S_FALSE && !members) return S_OK;
    if (result != S_OK || !members) {
        if (members) members->Release();
        return ReportFailure(L"IDiaSymbol::findChildren(member)", FAILED(result) ? result : E_UNEXPECTED);
    }

    while (true) {
        IDiaSymbol* member = nullptr;
        bool hasMember = false;
        result = FetchNext(members, &member, hasMember);
        if (FAILED(result) || !hasMember) {
            if (member) member->Release();
            if (FAILED(result)) ReportFailure(L"IDiaEnumSymbols::Next(member)", result);
            break;
        }
        ++memberCount;
        std::wstring memberName;
        result = ReadName(member, memberName);
        if (FAILED(result)) {
            std::fwprintf(stderr, L"Native field member name unavailable; candidate owner anchors are blocked: 0x%08X\n",
                          static_cast<unsigned int>(result));
            for (const std::wstring& candidate : memberCandidates) {
                result = WriteIncompleteMember(ownerName, candidate, output);
                if (FAILED(result)) break;
            }
            member->Release();
            if (FAILED(result)) break;
            continue;
        }
        if (memberCandidates.find(memberName) == memberCandidates.end()) {
            member->Release();
            continue;
        }
        DWORD dataKind = 0;
        result = member->get_dataKind(&dataKind);
        if (result != S_OK) {
            std::fwprintf(stderr, L"Native field data kind unavailable; its owner/member anchor is blocked: 0x%08X\n",
                          static_cast<unsigned int>(FAILED(result) ? result : E_UNEXPECTED));
            result = WriteIncompleteMember(ownerName, memberName, output);
            member->Release();
            if (FAILED(result)) break;
            continue;
        }
        if (dataKind == DataIsMember) {
            IDiaSymbol* type = nullptr;
            result = member->get_type(&type);
            if (result != S_OK || !type) {
                if (type) type->Release();
                std::fwprintf(stderr, L"Native field type symbol unavailable; its owner/member anchor is blocked: 0x%08X\n",
                              static_cast<unsigned int>(FAILED(result) ? result : E_UNEXPECTED));
                result = WriteIncompleteMember(ownerName, memberName, output);
                member->Release();
                if (FAILED(result)) break;
                continue;
            }
            result = WriteMember(member, type, ownerName, memberName,
                                 names, output, matchedCount);
            type->Release();
        }
        member->Release();
        if (FAILED(result)) break;
    }
    members->Release();
    return result;
}

bool NativeFieldUseSiteExtractor::ReadNames(const std::filesystem::path& path,
                                             std::set<std::wstring>& names) {
    std::ifstream input(path, std::ios::binary);
    if (!input) return false;
    std::string line;
    while (std::getline(input, line)) {
        const int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, line.data(),
                                               static_cast<int>(line.size()), nullptr, 0);
        if (length <= 0) return false;
        std::wstring name(static_cast<size_t>(length), L'\0');
        MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, line.data(), static_cast<int>(line.size()),
                            name.data(), length);
        if (!name.empty()) names.insert(std::move(name));
    }
    return !names.empty();
}

bool NativeFieldUseSiteExtractor::ReadFieldCandidates(
    const std::filesystem::path& path,
    std::map<std::wstring, std::set<std::wstring>>& candidates) {
    std::ifstream input(path, std::ios::binary);
    if (!input) return false;
    std::string line;
    while (std::getline(input, line)) {
        const size_t separator = line.find('\t');
        if (separator == std::string::npos || separator == 0 || separator + 1 >= line.size()
            || line.find('\t', separator + 1) != std::string::npos) return false;
        const std::string ownerUtf8 = line.substr(0, separator);
        const std::string memberUtf8 = line.substr(separator + 1);
        const int ownerLength = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, ownerUtf8.data(),
                                                    static_cast<int>(ownerUtf8.size()), nullptr, 0);
        const int memberLength = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, memberUtf8.data(),
                                                     static_cast<int>(memberUtf8.size()), nullptr, 0);
        if (ownerLength <= 0 || memberLength <= 0) return false;
        std::wstring owner(static_cast<size_t>(ownerLength), L'\0');
        std::wstring member(static_cast<size_t>(memberLength), L'\0');
        MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, ownerUtf8.data(),
                            static_cast<int>(ownerUtf8.size()), owner.data(), ownerLength);
        MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, memberUtf8.data(),
                            static_cast<int>(memberUtf8.size()), member.data(), memberLength);
        candidates[owner].insert(std::move(member));
    }
    return !input.bad();
}

HRESULT NativeFieldUseSiteExtractor::WriteFields(
    const std::set<std::wstring>& names,
    const std::map<std::wstring, std::set<std::wstring>>& candidates,
    std::ofstream& output) {
    IDiaEnumSymbols* udts = nullptr;
    HRESULT result = _global->findChildren(SymTagUDT, nullptr, nsNone, &udts);
    if (result != S_OK || !udts) {
        if (udts) udts->Release();
        return ReportFailure(L"IDiaSymbol::findChildren(UDT)", FAILED(result) ? result : E_UNEXPECTED);
    }

    output << "kind\tudt\tmember\toffset\tsize\ttypeTag\ttypeName\n";
    if (!output) {
        udts->Release();
        return ReportFailure(L"field evidence header write", HRESULT_FROM_WIN32(ERROR_WRITE_FAULT));
    }
    unsigned long udtCount = 0;
    unsigned long memberCount = 0;
    unsigned long matchedCount = 0;
    unsigned long candidateUdtCount = 0;
    while (true) {
        IDiaSymbol* udt = nullptr;
        bool hasUdt = false;
        result = FetchNext(udts, &udt, hasUdt);
        if (FAILED(result) || !hasUdt) {
            if (udt) udt->Release();
            if (FAILED(result)) ReportFailure(L"IDiaEnumSymbols::Next(UDT)", result);
            break;
        }
        ++udtCount;
        std::wstring ownerName;
        result = ReadName(udt, ownerName);
        if (FAILED(result)) {
            udt->Release();
            result = ReportFailure(L"IDiaSymbol::get_name(UDT)", result);
            break;
        }
        const auto candidate = candidates.find(ownerName);
        if (candidate == candidates.end()) {
            result = S_OK;
        } else {
            ++candidateUdtCount;
            result = WriteUdtFields(udt, ownerName, candidate->second,
                                    names, output, memberCount, matchedCount);
        }
        udt->Release();
        if (FAILED(result)) break;
    }
    udts->Release();
    if (FAILED(result)) return result;
    if (udtCount == 0) return ReportFailure(L"PDB UDT enumeration (empty)", E_UNEXPECTED);
    if (!output) return ReportFailure(L"field evidence stream state", HRESULT_FROM_WIN32(ERROR_WRITE_FAULT));
    std::fwprintf(stderr, L"PDB UDT scan: UDT symbols=%lu candidate UDTs=%lu candidate members=%lu matched fields=%lu\n",
                  udtCount, candidateUdtCount, memberCount, matchedCount);
    return S_OK;
}

int NativeFieldUseSiteExtractor::Run(int argc, wchar_t** argv) {
    if (argc != 5 && argc != 8) {
        std::fwprintf(stderr,
            L"usage: NativeFieldUseSiteExtract.exe <msdia140.dll> <pdb> <guid-with-braces> <age> [<enum-names.txt> <field-candidates.tsv> <output.tsv>]\n");
        return 2;
    }
    const HRESULT initResult = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (FAILED(initResult)) {
        std::fwprintf(stderr, L"CoInitializeEx 0x%08X\n", initResult);
        return 3;
    }

    struct ApartmentGuard {
        ~ApartmentGuard() { CoUninitialize(); }
    } apartment;
    NativeFieldUseSiteExtractor extractor;
    HRESULT result = NoRegCoCreate(argv[1], CLSID_DiaSource, IID_IDiaDataSource,
                                   reinterpret_cast<void**>(&extractor._source));
    if (FAILED(result)) {
        std::fwprintf(stderr, L"NoRegCoCreate 0x%08X\n", result);
        return 4;
    }

    GUID expected{};
    if (FAILED(CLSIDFromString(argv[3], &expected))) {
        std::fwprintf(stderr, L"invalid PDB GUID argument\n");
        return 5;
    }
    const DWORD age = static_cast<DWORD>(_wcstoui64(argv[4], nullptr, 10));
    result = extractor._source->loadAndValidateDataFromPdb(argv[2], &expected, 0, age);
    if (FAILED(result)) {
        std::fwprintf(stderr, L"loadAndValidateDataFromPdb 0x%08X\n", result);
        return 6;
    }

    if (argc == 5) {
        return 0;
    }

    std::set<std::wstring> names;
    if (!ReadNames(std::filesystem::path(argv[5]), names)) {
        std::fwprintf(stderr, L"failed to read UTF-8 enum name list\n");
        return 7;
    }
    std::map<std::wstring, std::set<std::wstring>> candidates;
    if (!ReadFieldCandidates(std::filesystem::path(argv[6]), candidates)) {
        std::fwprintf(stderr, L"failed to read UTF-8 field candidate list\n");
        return 7;
    }
    std::ofstream output(std::filesystem::path(argv[7]), std::ios::binary | std::ios::trunc);
    if (!output) {
        std::fwprintf(stderr, L"failed to create native field evidence output\n");
        return 8;
    }

    result = extractor._source->openSession(&extractor._session);
    if (FAILED(result)) {
        std::fwprintf(stderr, L"openSession 0x%08X\n", result);
        return 9;
    }
    result = extractor._session->get_globalScope(&extractor._global);
    if (FAILED(result)) {
        std::fwprintf(stderr, L"get_globalScope 0x%08X\n", result);
        return 10;
    }
    result = extractor.WriteFields(names, candidates, output);
    output.flush();
    if (result == S_OK && !output) {
        result = ReportFailure(L"field evidence stream flush", HRESULT_FROM_WIN32(ERROR_WRITE_FAULT));
    }
    output.close();
    if (result == S_OK && output.fail()) {
        result = ReportFailure(L"field evidence stream close", HRESULT_FROM_WIN32(ERROR_WRITE_FAULT));
    }
    if (FAILED(result)) {
        std::fwprintf(stderr, L"Native field extraction aborted: 0x%08X\n", static_cast<unsigned int>(result));
    }
    return FAILED(result) ? 11 : 0;
}

int wmain(int argc, wchar_t** argv) {
    return NativeFieldUseSiteExtractor::Run(argc, argv);
}
