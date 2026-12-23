module;

#include <cstdint>

export module math;

export namespace math {

constexpr std::int64_t add(std::int64_t a, std::int64_t b) { return a + b; }

int square(int x);

}  // namespace math

int math::square(int x) { return x * x; }
