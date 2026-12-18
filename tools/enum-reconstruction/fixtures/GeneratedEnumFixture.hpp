// Generated-header declarations used to test qualified SDK repairs.
#include <cstdint>

namespace SDK {
// Enum Fixture.Plain
// NumValues: 0x0002
enum class EPlain : std::uint8_t {
	PlainZero = 0,
	PlainThird = 2,
	Plain_MAX = 3,
};

// Enum Fixture.ImplicitSequence
// NumValues: 0x0006
enum class EImplicitSequence : std::uint8_t {
	ImplicitFirst = 0,
	ImplicitSecond = 1,
	ImplicitThird = 2,
	ImplicitGenerated = 10,
	ImplicitFourth,
	ImplicitFifth,
};

// Enum Fixture.ExplicitInvalid
// NumValues: 0x0002
enum class EExplicitInvalid : std::int32_t {
	InjectedFirst = 0,
	ExplicitInvalid_INVALID = -1,
};

// Enum Fixture.UnsignedBits
// NumValues: 0x0003
enum class EUnsignedBits : std::uint8_t {
	UnsignedZero = 0,
	TransientMiddle = 7,
	UnsignedAll = 255,
};

// Enum Fixture.Flags
// NumValues: 0x0004
enum class EFlags : std::uint8_t {
	FlagNone = 0,
	FlagRead = 1,
	FlagWrite = 2,
	MAX = 256,
};

// Enum Fixture.SignedValues
// NumValues: 0x0005
enum class ESignedValues : std::int8_t {
	SignedMinus = -6,
	SignedZero = 0,
	SignedPlus = 9,
	Signed_MIN = -8,
	SignedUnderflow = -129,
};

// Enum Fixture.ExplicitMax
// NumValues: 0x0002
enum class EExplicitMax : std::uint8_t {
	ExplicitMaxNone = 0,
	ExplicitMax_MAX = 255,
};

// Enum Fixture.ExplicitMin
// NumValues: 0x0002
enum class EExplicitMin : std::int8_t {
	ExplicitMin_MIN = -128,
	ExplicitMinZero = 0,
};

// Enum Fixture.ExplicitCount
// NumValues: 0x0003
enum class EExplicitCount : std::uint16_t {
	ExplicitCountFirst = 2,
	ExplicitCount_COUNT = 500,
	GeneratedOnly = 123,
};

// Enum Fixture.OddSentinel
// NumValues: 0x0002
enum class EOddSentinel : std::uint64_t {
	OddSentinelNorth = 7,
	OddSentinelTerminal = 18446744073709551615ull,
};

// Enum Fixture.Sparse
// NumValues: 0x0002
enum class ESparse : std::uint8_t {
	SparseA = 1,
	SparseB = 64,
};

// Enum Fixture.DuplicateValue
// NumValues: 0x0003
enum class EDuplicateValue : std::int32_t {
	DuplicateA = 3,
	DuplicateB = 3,
	DuplicateGenerated = 3,
};

// Enum Fixture.PrefixStyle
// NumValues: 0x0003
enum class EPrefixStyle : std::uint8_t {
	A = 0,
	B = 1,
	C = 2,
};

// Enum Fixture.GroupedPrefixes
// NumValues: 0x0006
enum class EGroupedPrefixes : std::uint8_t {
	One = 1,
	Two = 2,
	Three = 3,
	Four = 4,
	Five = 5,
	Six = 6,
};

// Enum Fixture.PrefixAndNumeric
// NumValues: 0x0004
enum class EPrefixAndNumeric : std::uint8_t {
	A = 1,
	B = 2,
	C = 3,
	D = 127,
};

// Enum Fixture.Left.Shared
// NumValues: 0x0002
enum class EShared : std::uint32_t {
	LeftOnly = 1,
	RightOnly = 2,
};

// Enum Fixture.Incomplete
// NumValues: 0x0001
enum class EIncomplete : std::uint8_t {
	Ghost = 0,
};

inline int UsePrefixStyle() {
	return static_cast<int>(EPrefixStyle::A) + static_cast<int>(EPrefixStyle::B) + static_cast<int>(EPrefixStyle::C);
}

inline const char* PrefixComment() {
	return "EPrefixStyle::A";
}
} // namespace SDK
