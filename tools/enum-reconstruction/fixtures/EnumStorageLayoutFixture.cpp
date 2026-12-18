// Standalone ABI fixture showing why an enum's property storage representation matters.
#include <cstddef>
#include <cstdint>
#include <climits>
#include <array>
#include <type_traits>

#include "../../../Client/SDK/Basic.hpp"

namespace EnumStorageFixture {

/** Represents the native enum definition whose property is stored as one byte. */
enum class NativeMode : std::int32_t {
	Disabled = 0,
	Enabled = 1,
};

/** Native signed enum stored through Unreal's unsigned one-byte TEnumAsByte contract. */
enum class NativeSignedByteMode : std::int32_t {
	Invalid = -1,
	Enabled = 1,
};

/** Represents the original structure layout when the enum property uses byte storage. */
struct OriginalPropertyLayout {
	std::uint8_t leadingByte;
	SDK::T1ByteEnum<NativeMode> mode;
	std::uint32_t trailingValue;
};

struct SignedByteBackedLayout {
	std::uint8_t leadingByte;
	SDK::T1ByteEnum<NativeSignedByteMode> mode;
	std::uint32_t trailingValue;
};

/** Represents the broken layout if the enum is widened without its property wrapper. */
struct WidenedEnumLayout {
	std::uint8_t leadingByte;
	NativeMode mode;
	std::uint32_t trailingValue;
};

static_assert(sizeof(SDK::T1ByteEnum<NativeMode>) == 1);
static_assert(alignof(SDK::T1ByteEnum<NativeMode>) == alignof(std::uint8_t));
static_assert(std::is_standard_layout_v<SDK::T1ByteEnum<NativeMode>>);
static_assert(std::is_trivially_copyable_v<SDK::T1ByteEnum<NativeMode>>);
static_assert(offsetof(SDK::T1ByteEnum<NativeMode>, EnumValue) == 0);
static_assert(sizeof(SDK::T1ByteEnum<NativeSignedByteMode>) == 1);
static_assert(alignof(SDK::T1ByteEnum<NativeSignedByteMode>) == alignof(std::uint8_t));
static_assert(std::is_standard_layout_v<SDK::T1ByteEnum<NativeSignedByteMode>>);
static_assert(std::is_trivially_copyable_v<SDK::T1ByteEnum<NativeSignedByteMode>>);
static_assert(!std::is_trivially_default_constructible_v<SDK::T1ByteEnum<NativeSignedByteMode>>);
static_assert(offsetof(SDK::T1ByteEnum<NativeSignedByteMode>, EnumValue) == 0);
static_assert(offsetof(OriginalPropertyLayout, trailingValue) == 4);
static_assert(offsetof(SignedByteBackedLayout, mode) == 1);
static_assert(offsetof(SignedByteBackedLayout, trailingValue) == 4);
static_assert(offsetof(WidenedEnumLayout, trailingValue) == 8);
static_assert(sizeof(OriginalPropertyLayout) == 8);
static_assert(sizeof(SignedByteBackedLayout) == 8);
static_assert(sizeof(WidenedEnumLayout) == 12);
static_assert(sizeof(SDK::TArray<NativeMode>) == 0x10);
static_assert(alignof(SDK::TArray<NativeMode>) == 8);
static_assert(sizeof(SDK::TArray<SDK::T1ByteEnum<NativeMode>>) == 0x10);
static_assert(alignof(SDK::TArray<SDK::T1ByteEnum<NativeMode>>) == 8);
static_assert(sizeof(SDK::TArray<SDK::T1ByteEnum<NativeMode>>) == sizeof(SDK::TArray<NativeMode>));
static_assert(alignof(SDK::TArray<SDK::T1ByteEnum<NativeMode>>) == alignof(SDK::TArray<NativeMode>));

/** Confirms the MSVC x64 plain-char behavior required by native char enums. */
static_assert(CHAR_MIN == -128);

/** Keeps negative native char values valid through the verified byte wrapper. */
enum class NativeCharMode : char {
	Invalid = -1,
};

constexpr SDK::T1ByteEnum<NativeCharMode> WrappedInvalid = NativeCharMode::Invalid;
static_assert(WrappedInvalid.EnumValue == 255);
static_assert(static_cast<NativeCharMode>(WrappedInvalid) == NativeCharMode::Invalid);

/** The wrapper matches TEnumAsByte's raw unsigned byte conversion: -1 is stored as 255. */
constexpr SDK::T1ByteEnum<NativeSignedByteMode> WrappedSignedInvalid = NativeSignedByteMode::Invalid;
static_assert(WrappedSignedInvalid.EnumValue == 255);
static_assert(static_cast<std::int32_t>(static_cast<NativeSignedByteMode>(WrappedSignedInvalid)) == 255);

constexpr bool VerifyByteWrapperMemberOperations()
{
	SDK::T1ByteEnum<NativeMode> mode = NativeMode::Disabled;
	mode = NativeMode::Enabled;
	return mode == NativeMode::Enabled && static_cast<NativeMode>(mode) == NativeMode::Enabled
		&& static_cast<std::uint8_t>(mode) == 1;
}
static_assert(VerifyByteWrapperMemberOperations());

bool VerifyByteArrayOperations()
{
	using Storage = SDK::T1ByteEnum<NativeMode>;
	std::array<Storage, 3> elements{};
	SDK::TArray<Storage> array(elements.data(), 0, static_cast<std::int32_t>(elements.size()));
	if (!array.Add(NativeMode::Enabled) || !array.Add(NativeMode::Disabled)) return false;
	if (array.Num() != 2 || array[0] != NativeMode::Enabled || array[1] != NativeMode::Disabled) return false;
	const auto found = array.Find(NativeMode::Enabled);
	return found.has_value() && *found == NativeMode::Enabled
		&& array.GetDataPtr() + 1 == &elements[1];
}

} // namespace EnumStorageFixture

int main()
{
	return EnumStorageFixture::VerifyByteArrayOperations() ? 0 : 1;
}
