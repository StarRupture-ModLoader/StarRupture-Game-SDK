// Runs generated wrappers against a small fake object world: how each finds its
// function, what it does when there is none, and what it logs.
//
// wrapper-lookup.test.mjs builds and runs this. Built with TEST_LOADER_STUB
// defined it is the stand-in for the loader DLL that receives the warnings.

#include <Windows.h>

#include <cstdio>
#include <string>
#include <vector>

#ifdef TEST_LOADER_STUB

static std::vector<std::string> Messages;

extern "C" __declspec(dllexport) void ModLoaderSdkWarning(const char* Message)
{
	Messages.push_back(Message);
}

extern "C" __declspec(dllexport) int TestWarningCount()
{
	return static_cast<int>(Messages.size());
}

extern "C" __declspec(dllexport) const char* TestWarning(int Index)
{
	return Messages[Index].c_str();
}

#else

#include "SDK/Basic.hpp"
#include "SDK/CoreUObject_classes.hpp"
#include "SDK/Engine_classes.hpp"
#include "SDK/AuInventory_classes.hpp"
#include "SDK/AuInventory_parameters.hpp"
#include "SDK/BPFL_GenericWeaponAbilitiesHelpers_classes.hpp"
#include "SDK/BPFL_GenericWeaponAbilitiesHelpers_parameters.hpp"
#include "SDK/BPI_SetWeakpointState_classes.hpp"
#include "SDK/FacialAnimation_classes.hpp"
#include "SDK/WBP_DentLine_classes.hpp"

using namespace SDK;

// Basic.cpp's state, so each outcome of the proof can be run in turn.
namespace SDK::InSDKUtils
{
	extern volatile LONG ParmsSizeProof;
	extern volatile LONG ParmsSizeWarned;
	extern volatile LONG64 ParmsSizeRetryAt;
}

static void ForgetParmsSizeProof()
{
	InSDKUtils::ParmsSizeProof = 0;
	InSDKUtils::ParmsSizeWarned = 0;
	InSDKUtils::ParmsSizeRetryAt = 0;
}

static std::vector<std::string> Names{ "None" };

static int32 NameIndex(const std::string& Name)
{
	for (size_t i = 0; i < Names.size(); ++i)
	{
		if (Names[i] == Name)
			return static_cast<int32>(i);
	}
	Names.push_back(Name);
	return static_cast<int32>(Names.size() - 1);
}

// The game functions the SDK needs to turn names into text and back.
struct RawString
{
	wchar_t* Data;
	int32 Num;
	int32 Max;
};

static void FakeAppendString(const FName* Name, RawString& Out)
{
	const std::string& Text = Names[Name->ComparisonIndex];
	for (size_t i = 0; i <= Text.size(); ++i)
		Out.Data[i] = static_cast<wchar_t>(Text.c_str()[i]);
	Out.Num = static_cast<int32>(Text.size() + 1);
}

class FName UKismetStringLibrary::Conv_StringToName(const class FString& InString)
{
	return FName(NameIndex(InString.ToString()));
}

struct Call
{
	const UObject* Object;
	UFunction* Function;
	std::vector<uint8> Parms;
	uint32 Flags;
};

static std::vector<Call> Calls;

static void FakeProcessEvent(const UObject* Object, UFunction* Function, void* Parms)
{
	const uint16 Size = *reinterpret_cast<const uint16*>(&Function->Pad_B4[2]);
	const uint8* Bytes = static_cast<const uint8*>(Parms);
	Calls.push_back({ Object, Function, Parms ? std::vector<uint8>(Bytes, Bytes + Size) : std::vector<uint8>(),
		static_cast<uint32>(Function->FunctionFlags) });
}

static void* VTable[0x100];
static std::vector<UObject*> Objects;

template<typename Type>
static Type* NewObject(const char* Name, UClass* Class, size_t Size = sizeof(Type))
{
	void* Memory = ::operator new(Size, std::align_val_t(16));
	memset(Memory, 0, Size);
	UObject* Object = static_cast<UObject*>(Memory);
	Object->VTable = VTable;
	Object->Class = Class;
	Object->Name = FName(NameIndex(Name));
	Object->Index = static_cast<int32>(Objects.size());
	Objects.push_back(Object);
	return static_cast<Type*>(Object);
}

static UClass* MetaClass;
static UClass* MetaFunction;

static UClass* NewClass(const char* Name, UClass* Super = nullptr)
{
	UClass* Class = NewObject<UClass>(Name, MetaClass);
	Class->CastFlags = EClassCastFlags::Class;
	Class->SuperStruct = Super;
	Class->ClassDefaultObject = NewObject<UObject>(Name, Class, 0x1000);
	return Class;
}

static UFunction* NewFunction(UClass* Owner, const char* Name, size_t ParmsSize, uint32 Flags = 0)
{
	UFunction* Function = NewObject<UFunction>(Name, MetaFunction);
	Function->Outer = Owner;
	Function->FunctionFlags = static_cast<EFunctionFlags>(Flags);
	*reinterpret_cast<uint16*>(&Function->Pad_B4[2]) = static_cast<uint16>(ParmsSize);
	Function->Next = Owner->Children;
	Owner->Children = Function;
	return Function;
}

static FUObjectItem Items[0x400];
static FUObjectItem* Chunks[1] = { Items };
static TUObjectArray ObjectArray;

static void PublishObjects()
{
	for (size_t i = 0; i < Objects.size(); ++i)
		Items[i].Object = Objects[i];
	ObjectArray.Objects = Chunks;
	ObjectArray.NumElements = static_cast<int32>(Objects.size());
	ObjectArray.MaxElements = 0x400;
	ObjectArray.NumChunks = 1;
	ObjectArray.MaxChunks = 1;
}

static int Failures = 0;

#define CHECK(Condition) \
	do { if (!(Condition)) { ++Failures; printf("FAIL line %d: %s\n", __LINE__, #Condition); } } while (false)

static int (*WarningCount)();
static const char* (*Warning)(int);

// True when exactly one new warning holds every part.
static bool Warned(int Before, std::initializer_list<const char*> Parts)
{
	if (WarningCount() != Before + 1)
		return false;
	for (const char* Part : Parts)
	{
		if (!strstr(Warning(Before), Part))
			return false;
	}
	return true;
}

static UFunction* HostFunction;

static UFunction* FakeHostLookup(const UObject*, uint64)
{
	return HostFunction;
}

int main()
{
	const HMODULE Loader = LoadLibraryW(L"StarRupture-ModLoader-Core.dll");
	if (!Loader)
		return printf("FAIL: the loader stand-in did not load\n"), 1;
	WarningCount = reinterpret_cast<int (*)()>(GetProcAddress(Loader, "TestWarningCount"));
	Warning = reinterpret_cast<const char* (*)(int)>(GetProcAddress(Loader, "TestWarning"));

	VTable[Offsets::ProcessEventIdx] = reinterpret_cast<void*>(&FakeProcessEvent);
	FName::InitManually(reinterpret_cast<void*>(&FakeAppendString));

	MetaClass = NewObject<UClass>("Class", nullptr);
	MetaClass->Class = MetaClass;
	MetaClass->CastFlags = EClassCastFlags::Class;
	MetaFunction = NewObject<UClass>("Function", MetaClass);
	MetaFunction->CastFlags = EClassCastFlags::Function;

	UClass* Line = NewClass("WBP_DentLine_C");
	// Context only: the struct's other members are Blueprint locals.
	UFunction* Paint = NewFunction(Line, "OnPaint", 0x30);
	UClass* ChildLine = NewClass("ChildLine_C", Line);
	UClass* Empty = NewClass("Empty_C");

	UClass* Weakpoint = NewClass("BPI_SetWeakpointState_C");
	UFunction* WeakpointFunction = NewFunction(Weakpoint, "SetWeakpointState", 1);
	UClass* Overrider = NewClass("Overrider_C");
	UFunction* OverrideFunction = NewFunction(Overrider, "SetWeakpointState", 1);
	UClass* Resized = NewClass("Resized_C");
	NewFunction(Resized, "SetWeakpointState", 8);

	// Parameter sizes as the engine counts them: up to the end of the last one.
	UClass* CurveSource = NewClass("CurveSourceInterface");
	UFunction* CurveValue = NewFunction(CurveSource, "GetCurveValue", 12, 0x8);
	UClass* AudioCurve = NewClass("AudioCurveSourceComponent");
	// The same functions with other parameter sizes than the compiled ones.
	UClass* ResizedCurves = NewClass("ResizedCurves_C");
	NewFunction(ResizedCurves, "GetCurveValue", 16, 0x8);
	NewFunction(ResizedCurves, "GetBindingName", 16);
	NewFunction(ResizedCurves, "GetCurves", 32);

	UClass* Inventory = NewClass("AuInventoryBPF");

	using TraceParms = Params::BPFL_GenericWeaponAbilitiesHelpers_C_CreateTraceDataBasedOnConfig;
	UClass* Helpers = NewClass("BPFL_GenericWeaponAbilitiesHelpers_C");
	UFunction* Trace = NewFunction(Helpers, "CreateTraceDataBasedOnConfig",
		offsetof(TraceParms, OutTraceData) + sizeof(TraceParms::OutTraceData));

	PublishObjects();
	UObject::GObjects.InitManually(&ObjectArray);

	UObject* Object = NewObject<UObject>("Instance", Line, 0x2000);

	// Direct hit.
	FPaintContext Context{};
	memset(&Context, 0x5A, sizeof(Context));
	const FPaintContext Original = Context;
	static_cast<const UWBP_DentLine_C*>(Object)->OnPaint(Context);
	CHECK(Calls.size() == 1 && Calls.back().Function == Paint && Calls.back().Object == Object);
	CHECK(WarningCount() == 0);

	// Inherited.
	Object->Class = ChildLine;
	static_cast<const UWBP_DentLine_C*>(Object)->OnPaint(Context);
	CHECK(Calls.size() == 2 && Calls.back().Function == Paint);
	CHECK(WarningCount() == 0);

	// Miss: no call, one warning however often, and the in/out argument is kept.
	Object->Class = Empty;
	int Before = WarningCount();
	Context = Original;
	static_cast<const UWBP_DentLine_C*>(Object)->OnPaint(Context);
	static_cast<const UWBP_DentLine_C*>(Object)->OnPaint(Context);
	CHECK(Calls.size() == 2);
	CHECK(Warned(Before, { "WBP_DentLine_C.OnPaint", "not found" }));
	CHECK(memcmp(&Context, &Original, sizeof(Context)) == 0);

	// Interface: the object's class does not declare it.
	IBPI_SetWeakpointState_C* AsInterface = reinterpret_cast<IBPI_SetWeakpointState_C*>(Object);
	AsInterface->SetWeakpointState(true);
	CHECK(Calls.size() == 3 && Calls.back().Function == WeakpointFunction && Calls.back().Object == Object);
	CHECK(Calls.back().Parms == std::vector<uint8>{ 1 });

	// Override on the implementer.
	Object->Class = Overrider;
	AsInterface->SetWeakpointState(false);
	CHECK(Calls.size() == 4 && Calls.back().Function == OverrideFunction);

	// A host lookup that only has the stand-in falls back to the interface.
	HostFunction = reinterpret_cast<UFunction*>(InSDKUtils::InertFunction);
	InSDKUtils::FindFunctionOverride = &FakeHostLookup;
	AsInterface->SetWeakpointState(true);
	CHECK(Calls.size() == 5 && Calls.back().Function == WeakpointFunction);
	InSDKUtils::FindFunctionOverride = nullptr;

	// Sizes not proven yet, with no engine functions to read: the calls are made
	// and one line is logged, however many functions differ.
	Object->Class = Resized;
	Before = WarningCount();
	AsInterface->SetWeakpointState(true);
	AsInterface->SetWeakpointState(true);
	Object->Class = ResizedCurves;
	static_cast<const UAudioCurveSourceComponent*>(Object)->GetCurveValue(FName());
	CHECK(Calls.size() == 8);
	CHECK(Warned(Before, { "aren't checked yet", "BPI_SetWeakpointState_C.SetWeakpointState", "reads 8 bytes", "not the 1 " }));
	CHECK(!strstr(Warning(Before), "in this game"));
	CHECK(InSDKUtils::ParmsSizeProof == 0);
	Object->Class = Resized;

	// One function missing, then one with no size: still not proven.
	UClass* Math = NewClass("kismetmathlibrary");
	UFunction* AddInt = NewFunction(Math, "Add_IntInt", 12);
	UFunction* AddVector = NewFunction(Math, "Add_VectorVector", 72);
	PublishObjects();
	InSDKUtils::ParmsSizeRetryAt = 0;
	AsInterface->SetWeakpointState(true);
	CHECK(Calls.size() == 9 && InSDKUtils::ParmsSizeProof == 0);
	UClass* Strings = NewClass("KismetStringLibrary");
	UFunction* Len = NewFunction(Strings, "Len", 0);
	PublishObjects();
	InSDKUtils::ParmsSizeRetryAt = 0;
	AsInterface->SetWeakpointState(true);
	CHECK(Calls.size() == 10 && InSDKUtils::ParmsSizeProof == 0);
	const auto SetSize = [](UFunction* Function, uint16 Size) { *reinterpret_cast<uint16*>(&Function->Pad_B4[2]) = Size; };

	// A retry waits, so right sizes are not seen at once.
	SetSize(Len, 20);
	AsInterface->SetWeakpointState(true);
	CHECK(Calls.size() == 11 && InSDKUtils::ParmsSizeProof == 0);
	CHECK(WarningCount() == Before + 1);

	// One wrong size: nothing is skipped, one line, and no second try.
	ForgetParmsSizeProof();
	SetSize(AddInt, 16);
	Before = WarningCount();
	AsInterface->SetWeakpointState(true);
	SetSize(AddInt, 12);
	InSDKUtils::ParmsSizeRetryAt = 0;
	AsInterface->SetWeakpointState(true);
	CHECK(Calls.size() == 13 && InSDKUtils::ParmsSizeProof == 2);
	CHECK(Warned(Before, { "can't be checked in this game" }));
	Calls.resize(5);

	// Too early, then found to read wrong: each line once.
	ForgetParmsSizeProof();
	SetSize(Len, 0);
	Before = WarningCount();
	AsInterface->SetWeakpointState(true);
	CHECK(Warned(Before, { "aren't checked yet" }));
	SetSize(AddInt, 0);
	SetSize(AddVector, 0);
	InSDKUtils::ParmsSizeRetryAt = 0;
	Before = WarningCount();
	AsInterface->SetWeakpointState(true);
	AsInterface->SetWeakpointState(true);
	CHECK(Calls.size() == 8 && InSDKUtils::ParmsSizeProof == 2);
	CHECK(Warned(Before, { "can't be checked in this game" }));
	Calls.resize(5);

	// All three read 0 from the start: settled at once, and never tried again.
	ForgetParmsSizeProof();
	Before = WarningCount();
	AsInterface->SetWeakpointState(true);
	CHECK(InSDKUtils::ParmsSizeProof == 2 && InSDKUtils::ParmsSizeRetryAt == 0);
	CHECK(Warned(Before, { "can't be checked in this game" }));
	SetSize(AddInt, 12);
	SetSize(AddVector, 72);
	SetSize(Len, 20);
	AsInterface->SetWeakpointState(true);
	CHECK(Calls.size() == 7 && InSDKUtils::ParmsSizeProof == 2);
	CHECK(WarningCount() == Before + 1);
	Calls.resize(5);

	// Proven. Size mismatch: one warning however often, and no call.
	ForgetParmsSizeProof();
	Before = WarningCount();
	AsInterface->SetWeakpointState(true);
	AsInterface->SetWeakpointState(true);
	CHECK(Calls.size() == 5 && InSDKUtils::ParmsSizeProof == 1);
	CHECK(Warned(Before, { "BPI_SetWeakpointState_C.SetWeakpointState", "takes 8 bytes", "not the 1 ", "does nothing" }));

	// Implementer's own wrapper of an interface function, with a return value
	// and the native flag put back afterwards.
	Object->Class = AudioCurve;
	const UAudioCurveSourceComponent* Component = static_cast<const UAudioCurveSourceComponent*>(Object);
	Before = WarningCount();
	CHECK(Component->GetCurveValue(FName()) == 0.0f);
	CHECK(Calls.size() == 6 && Calls.back().Function == CurveValue && Calls.back().Flags == 0x408);
	CHECK(static_cast<uint32>(CurveValue->FunctionFlags) == 0x8);
	CHECK(WarningCount() == Before);

	// Miss: a return value and a pure output come back empty.
	Before = WarningCount();
	FName Binding = Component->GetBindingName();
	CHECK(Binding.IsNone());
	CHECK(Warned(Before, { "CurveSourceInterface.GetBindingName", "not found" }));
	TArray<FNamedCurveValue> Values(reinterpret_cast<FNamedCurveValue*>(Object), 3, 3);
	Component->GetCurves(&Values);
	CHECK(Values.Num() == 0);
	Component->GetCurves(nullptr);
	CHECK(Calls.size() == 6);

	// Size mismatch: a return value and a pure output come back empty.
	Object->Class = ResizedCurves;
	Before = WarningCount();
	CHECK(Component->GetCurveValue(FName()) == 0.0f);
	CHECK(Warned(Before, { "CurveSourceInterface.GetCurveValue", "takes 16 bytes" }));
	Before = WarningCount();
	CHECK(Component->GetBindingName().IsNone());
	CHECK(Warned(Before, { "CurveSourceInterface.GetBindingName", "takes 16 bytes" }));
	Values = TArray<FNamedCurveValue>(reinterpret_cast<FNamedCurveValue*>(Object), 3, 3);
	Component->GetCurves(&Values);
	CHECK(Values.Num() == 0);
	CHECK(Calls.size() == 6);

	// An FText left with no data reads as empty.
	FText Text{};
	CHECK(Text.ToString().empty() && Text.GetStringRef().ToString().empty());

	// Miss on a static native wrapper with an in/out struct.
	Before = WarningCount();
	FAuItemSlot Slot{};
	memset(&Slot, 0x5A, sizeof(Slot));
	const FAuItemSlot Kept = Slot;
	UAuInventoryBPF::ClearSlot(Slot);
	CHECK(memcmp(&Slot, &Kept, sizeof(Slot)) == 0);
	CHECK(Warned(Before, { "AuInventoryBPF.ClearSlot", "not found" }));
	CHECK(Calls.size() == 6);

	// Hit on the cached static native wrapper, on the first call and from the cache.
	UFunction* Clear = NewFunction(Inventory, "ClearSlot", sizeof(FAuItemSlot));
	Before = WarningCount();
	UAuInventoryBPF::ClearSlot(Slot);
	UAuInventoryBPF::ClearSlot(Slot);
	CHECK(Calls.size() == 8 && Calls[6].Function == Clear && Calls[7].Function == Clear);
	CHECK(Calls.back().Object == Inventory->ClassDefaultObject && (Calls.back().Flags & 0x400));
	CHECK(!(static_cast<uint32>(Clear->FunctionFlags) & 0x400));
	CHECK(WarningCount() == Before);

	// Size mismatch on the cached wrapper: no call, and the in/out struct is kept.
	*reinterpret_cast<uint16*>(&Clear->Pad_B4[2]) = static_cast<uint16>(sizeof(FAuItemSlot) + 8);
	memset(&Slot, 0x5A, sizeof(Slot));
	UAuInventoryBPF::ClearSlot(Slot);
	CHECK(memcmp(&Slot, &Kept, sizeof(Slot)) == 0);
	CHECK(Warned(Before, { "AuInventoryBPF.ClearSlot", "bytes of parameters" }));
	CHECK(Calls.size() == 8);
	Before = WarningCount();

	// Hit on a Blueprint's reloadable wrapper, on the first lookup and the recheck.
	const FAuCustomTargetHandle Target{};
	UBPFL_GenericWeaponAbilitiesHelpers_C::CreateTraceDataBasedOnConfig(Target, nullptr, nullptr, nullptr, nullptr);
	UBPFL_GenericWeaponAbilitiesHelpers_C::CreateTraceDataBasedOnConfig(Target, nullptr, nullptr, nullptr, nullptr);
	CHECK(Calls.size() == 10 && Calls[8].Function == Trace && Calls[9].Function == Trace);
	CHECK(Calls.back().Object == Helpers->ClassDefaultObject);
	CHECK(WarningCount() == Before);

	// Names differ only in case from what the wrapper asks for, as the engine
	// keeps whichever spelling it registered first.
	UFunction* Project = NewFunction(Math, "ProjectVectorOnToPlane", 0x48);
	PublishObjects();
	CHECK(Math->GetFunction("KismetMathLibrary", "ProjectVectorOntoPlane") == Project);
	CHECK(Math->GetFunction("KismetMathLibrary", "ProjectVectorOnPlane") == nullptr);
	CHECK(UObject::FindClassFast("KismetMathLibrary") == Math);
	CHECK(UObject::FindClass("CLASS KismetMathLibrary") == Math);
	CHECK(UObject::FindClassFast("KismetMathLib") == nullptr);

	// An interface pointer made by a C++ upcast is not the object's address.
	UAudioCurveSourceComponent* Mutable = static_cast<UAudioCurveSourceComponent*>(Object);
	printf("interface upcast offset: 0x%zX\n",
		reinterpret_cast<size_t>(static_cast<ICurveSourceInterface*>(Mutable)) - reinterpret_cast<size_t>(Mutable));

	for (int i = 0; i < WarningCount(); ++i)
		printf("%s\n", Warning(i));
	printf("%s: %zu calls, %d warnings, %d failures\n", Failures ? "FAIL" : "PASS", Calls.size(), WarningCount(), Failures);
	return Failures ? 1 : 0;
}

#endif
