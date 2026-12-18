// Test-only native enums used to validate DIA extraction and SDK qualification.
#include <cstdint>
namespace Fixture {
enum Plain : std::uint8_t { PlainZero = 0, PlainNext = 1, PlainThird = 2 };
enum ImplicitSequence : std::uint8_t { ImplicitFirst = 0, ImplicitSecond, ImplicitThird, ImplicitFourth, ImplicitFifth };
enum ExplicitMax : std::uint8_t { ExplicitMaxNone = 0, ExplicitMax_MAX = 255 };
enum ExplicitMin : std::int8_t { ExplicitMin_MIN = -128, ExplicitMinZero = 0 };
enum ExplicitCount : std::uint16_t { ExplicitCountFirst = 2, ExplicitCount_COUNT = 500 };
enum ExplicitInvalid : std::int32_t { ExplicitInvalid_INVALID = -1 };
enum OddSentinel : std::uint64_t { OddSentinelNorth = 7, OddSentinelTerminal = 18446744073709551615ull };
enum SignedValues : std::int8_t { SignedMinus = -7, SignedZero = 0, SignedPlus = 9 };
enum UnsignedBits : std::uint8_t { UnsignedZero = 0, UnsignedAll = 255 };
enum Sparse : std::uint32_t { SparseA = 1, SparseB = 64, SparseC = 4096 };
enum DuplicateValue : std::int32_t { DuplicateA = 3, DuplicateB = 3 };
enum Flags : std::uint8_t { FlagNone = 0, FlagRead = 1, FlagWrite = 2 };
enum class Scoped : std::uint16_t { First = 1, Last = 600 };
struct Nested { enum class Inner : long long { Low = -9223372036854775807ll, High = 9223372036854775807ll, Lowest = (-9223372036854775807ll - 1) }; };
namespace Left { enum class Shared : unsigned { LeftOnly = 1 }; }
namespace Right { enum class Shared : unsigned { RightOnly = 2 }; }
enum class UInt64Boundary : std::uint64_t { Zero = 0, Max = 18446744073709551615ull };
enum PrefixStyle : std::uint8_t { Prefix_A = 0, Prefix_B = 1, Prefix_C = 2 };
// Exercises two independently qualified native identifier prefixes in one enum.
enum GroupedPrefixes : std::uint8_t { A_One = 1, A_Two = 2, A_Three = 3, B_Four = 4, B_Five = 5, B_Six = 6 };
// Exercises a proven identifier transform with a numeric value outside the generated type.
enum PrefixAndNumeric : std::int16_t { Numeric_A = 1, Numeric_B = 2, Numeric_C = 3, Numeric_D = -129 };
enum class Incomplete : std::uint8_t;
Incomplete* IncompletePointer = nullptr;
}
int main() {
	volatile auto a = Fixture::PlainNext;
	volatile auto b = Fixture::ExplicitMax_MAX;
	volatile auto c = Fixture::ExplicitMin_MIN;
	volatile auto d = Fixture::ExplicitCount_COUNT;
	volatile auto e = Fixture::ExplicitInvalid_INVALID;
	volatile auto f = Fixture::OddSentinelTerminal;
	volatile auto g = Fixture::SignedMinus;
	volatile auto h = Fixture::UnsignedAll;
	volatile auto i = Fixture::SparseC;
	volatile auto j = Fixture::DuplicateB;
	volatile auto k = Fixture::FlagWrite;
	volatile auto l = Fixture::Scoped::Last;
	volatile auto m = Fixture::Nested::Inner::Lowest;
	volatile auto n = Fixture::Left::Shared::LeftOnly;
	volatile auto o = Fixture::Right::Shared::RightOnly;
	volatile auto q = Fixture::UInt64Boundary::Max;
	volatile auto r = Fixture::Numeric_A;
	volatile auto t = Fixture::Prefix_B;
	volatile auto u = Fixture::Prefix_C;
	volatile auto v = Fixture::ImplicitThird;
	volatile auto w = Fixture::ImplicitFifth;
	volatile auto x = Fixture::A_One;
	volatile auto y = Fixture::Numeric_A;
	return static_cast<int>(a + b + c + d + e + f + g + h + i + j + k + v
	    + w + x + y + static_cast<int>(l) + static_cast<int>(m) + static_cast<int>(n) + static_cast<int>(o)
	    + static_cast<int>(q) + r + t + u);
}
